"""Suggested wording changes to partner contracts (pure functions)."""
from types import SimpleNamespace

import pytest

from app.core.errors import BadRequestError
from app.partners.clause_changes import (
    ChangeIn,
    addendum_clause_text,
    apply_changes,
    build_change,
    is_waiting,
    signed_wording,
    with_refs,
)
from app.partners.contract_terms import DEFAULT_CLAUSES, Clause


def ch(id, action, ref=None, new_title=None, new_content=None, old_title=None, **kw):
    base = dict(
        id=id, action=action, clause_ref=ref, new_title=new_title, new_content=new_content, old_title=old_title,
        status="accepted", applied_version=None, applied_in_id=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


CLAUSES = [
    {"ref": "parties", "title": "Who", "content": "A and B."},
    {"ref": "payouts", "title": "Payouts", "content": "Monthly."},
    {"ref": "changes", "title": "Changes", "content": "In writing."},
    {"ref": "signing", "title": "Signing", "content": "Both sign."},
]


def test_standard_and_own_sections_get_stable_refs():
    assert [c.ref for c in DEFAULT_CLAUSES][:2] == ["parties", "rates"]
    assert Clause(None, "Own", "x", row_id=42).ref == "t42"
    assert Clause(None, "Own", "x").ref == Clause(None, "Own", "y").ref  # same title, same ref, every run


def test_older_contracts_get_position_refs():
    assert [c["ref"] for c in with_refs([{"title": "A", "content": "a"}, {"title": "B", "content": "b"}])] == ["#1", "#2"]


def test_edit_remove_and_add_apply_in_order():
    out = apply_changes(CLAUSES, [
        ch(1, "edit", "payouts", "Payouts", "Weekly."),
        ch(2, "remove", "parties", old_title="Who"),
        ch(3, "add", None, "Fuel", "Full tank."),
        ch(4, "edit", "p3", "Fuel", "Half tank."),
    ])
    assert [c["ref"] for c in out] == ["payouts", "p3", "changes", "signing"]
    assert out[0]["content"] == "Weekly." and out[1]["content"] == "Half tank."


def test_new_sections_go_last_when_there_are_no_closing_sections():
    out = apply_changes(CLAUSES[:2], [ch(9, "add", None, "Fuel", "Full tank.")])
    assert out[-1]["ref"] == "p9"


def test_a_change_finds_its_section_by_old_title_after_a_rebuild():
    out = apply_changes(CLAUSES, [ch(1, "edit", "#2", "Payouts", "Weekly.", old_title="Payouts")])
    assert out[1] == {"ref": "payouts", "title": "Payouts", "content": "Weekly."}


def test_a_change_whose_section_is_gone_is_skipped():
    out = apply_changes(CLAUSES, [ch(1, "edit", "daily", "Daily", "x", old_title="Cars on a daily rate")])
    assert out == CLAUSES


def test_the_original_wording_is_not_changed():
    before = [dict(c) for c in CLAUSES]
    apply_changes(CLAUSES, [ch(1, "remove", "payouts", old_title="Payouts")])
    assert CLAUSES == before


def test_signed_wording_applies_only_signed_add_on_changes_in_signing_order():
    contract = SimpleNamespace(terms={"clauses": CLAUSES})
    changes = [
        ch(5, "edit", "payouts", "Payouts", "Every two weeks.", applied_in_id=20),
        ch(3, "edit", "payouts", "Payouts", "Weekly.", applied_in_id=10),
        ch(7, "remove", "parties", old_title="Who"),  # accepted, waiting: not signed yet
    ]
    out = signed_wording(contract, changes)
    assert out[1]["content"] == "Every two weeks." and out[0]["ref"] == "parties"


def test_only_unsent_unsigned_acceptances_wait_for_an_add_on():
    assert is_waiting(ch(1, "add"))
    assert not is_waiting(ch(1, "add", applied_version=2))  # already in the signed version
    assert not is_waiting(ch(1, "add", applied_in_id=9))
    assert not is_waiting(ch(1, "add", status="declined"))


def test_add_on_text_spells_out_each_change():
    text = addendum_clause_text([
        {"action": "add", "new_title": "Fuel", "new_content": "Full tank.", "old_title": None},
        {"action": "remove", "old_title": "Privacy", "new_title": None, "new_content": None},
        {"action": "edit", "old_title": "Payouts", "new_title": "Payouts", "new_content": "Weekly."},
    ])
    assert [t["title"] for t in text] == ["New section: Fuel", "Section removed: Privacy", "Section changed: Payouts"]
    assert "Weekly." in text[2]["content"]


CONTRACT = SimpleNamespace(id=1, tenant_id=1, partner_id=2, version=3)


def test_build_change_snapshots_the_old_wording():
    change = build_change(
        ChangeIn(action="edit", clause_ref="payouts", title="  Payouts ", content="Weekly.\n", reason=" Suits me "),
        with_refs(CLAUSES), contract=CONTRACT, proposed_by="partner", user_id=None,
    )
    assert (change.old_content, change.new_title, change.new_content, change.reason) == ("Monthly.", "Payouts", "Weekly.", "Suits me")
    assert change.status == "open" and change.round == 3


def test_agency_changes_are_accepted_at_once():
    change = build_change(ChangeIn(action="remove", clause_ref="payouts"), CLAUSES, contract=CONTRACT, proposed_by="agency", user_id=1)
    assert change.status == "accepted" and change.new_title is None and change.old_title == "Payouts"


@pytest.mark.parametrize("payload", [
    ChangeIn(action="edit", clause_ref="nope", title="x", content="y"),
    ChangeIn(action="edit", clause_ref="payouts", title="Payouts", content="Monthly."),
    ChangeIn(action="add", title="Only a title"),
    ChangeIn(action="edit", clause_ref="payouts", title="   ", content="x"),
])
def test_build_change_refuses_bad_suggestions(payload):
    with pytest.raises(BadRequestError):
        build_change(payload, CLAUSES, contract=CONTRACT, proposed_by="partner", user_id=None)
