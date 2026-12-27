"""AI output contract + validation gate."""
from __future__ import annotations


import pytest

from app.ai import fallback
from app.ai.contract import AIValidationError, validate_output

from .ai_helpers import make_bundle, valid_output as _out




def test_valid_output_passes():
    out = validate_output(_out(), make_bundle())
    assert out.should_surface and out.recommended_action


def test_malformed_json_rejected():
    with pytest.raises(AIValidationError) as e:
        validate_output("not json {", make_bundle())
    assert e.value.code == "malformed_output"


def test_cited_fact_not_in_context_rejected():
    with pytest.raises(AIValidationError) as e:
        validate_output(_out(cited_fact_labels=["nope"]), make_bundle())
    assert e.value.code == "cited_fact_not_in_context"


def test_cited_signal_not_in_context_rejected():
    with pytest.raises(AIValidationError) as e:
        validate_output(_out(cited_signal_ids=["ghost"]), make_bundle())
    assert e.value.code == "cited_signal_not_in_context"


def test_ungrounded_number_rejected():
    # 999 is not in the supplied facts
    with pytest.raises(AIValidationError) as e:
        validate_output(_out(explanation="Increase price by 999 now."), make_bundle())
    assert e.value.code == "ungrounded_number"


def test_grounded_number_from_fact_passes():
    # 40% == pct_change -0.4 ×100 ; 30000 and 12000 are facts
    out = validate_output(_out(explanation="Down 40% (30000 → 12000)."), make_bundle())
    assert out.recommended_action


def test_money_value_x100_is_not_grounded():
    """A currency fact (12000) must NOT ground a 100× inflated figure (1,200,000):
    the ×100 percent form is only allowed for fractional ratios, not money."""
    with pytest.raises(AIValidationError) as e:
        validate_output(_out(recommended_action="Wire 1200000 to the vendor."), make_bundle())
    assert e.value.code == "ungrounded_number"


def test_priority_adjustment_clamped():
    out = validate_output(_out(priority_adjustment=999), make_bundle())
    assert out.priority_adjustment == 20
    out2 = validate_output(_out(priority_adjustment=-999), make_bundle())
    assert out2.priority_adjustment == -20


def test_withheld_clears_action():
    out = validate_output(_out(cannot_recommend_reliably=True,
                               recommended_action="Do X"), make_bundle())
    assert out.recommended_action == ""


# ── the figure is right and the sentence is not ──────────────────────────────
_LOSS = [("subject", "Acme"), ("baseline_margin_pct", 0.05),
         ("current_margin_pct", -0.03), ("margin_drop_points", 0.08),
         ("cost_delta_pct", 0.1), ("price_change_pct", -0.08),
         ("recent_revenue", 65000.0), ("last_order_date", "2026-09-01")]


@pytest.mark.parametrize("sentence", [
    "Margin fell 8 points, from 5% to -3%.",
    "Cost rose 10% while the price fell 8%.",
    "Purchase cost is 10% higher and the selling price 8% lower.",
    "Recent revenue is 65,000.",
    "Recent revenue is 0.65 lakh.",                # the same amount, in its own unit
    "Cost is up 10%; the last order was on 2026-09-01.",
])
def test_a_sentence_that_says_what_the_facts_say_passes(sentence):
    validate_output(_out(explanation=sentence, cited_fact_labels=[]),
                    make_bundle(facts=_LOSS))


@pytest.mark.parametrize("sentence", [
    "Margin rose 8 points.",
    "The price went up by 8%.",
    "The selling price is 8% higher.",
    "Margin rose from 5% to -3%.",                 # a pair told backwards
    "Margin is now 3%.",                           # a loss, said as a profit
    "Recent revenue is 65,000 crore.",
    "Recent revenue is 65 crore.",
    "Cost moved 0%.",
    "Cost is up 10%; the last order was on 2026-09-02.",
])
def test_a_supplied_figure_told_wrongly_is_rejected(sentence):
    """Every digit here is in the facts. The direction, the unit, the sign or
    the date is not."""
    with pytest.raises(AIValidationError) as e:
        validate_output(_out(explanation=sentence, cited_fact_labels=[]),
                        make_bundle(facts=_LOSS))
    assert e.value.code == "ungrounded_number"


def test_the_backup_sentence_keeps_a_loss_a_loss_and_a_cut_a_cut():
    """It is what a person reads when no model text is there to correct it."""
    m = dict(_LOSS)
    assert "from 5% to -3%" in fallback.template(
        "MARGIN_DETERIORATION", m, "Acme")["explanation"]
    assert "rose 10% while the selling price fell 8%" in fallback.template(
        "COST_PASS_THROUGH", m, "Acme")["explanation"]
    assert "stayed about the same" in fallback.template(
        "COST_PASS_THROUGH", {**m, "price_change_pct": 0.0}, "Acme")["explanation"]
