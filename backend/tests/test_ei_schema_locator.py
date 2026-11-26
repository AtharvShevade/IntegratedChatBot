"""XBRL schema errors placed in a database table (error_improvement.schema_locator)."""
from types import SimpleNamespace as NS

from backend.error_improvement import schema_locator as sl


def test_fact_is_read_from_the_named_instance_line(tmp_path):
    p = tmp_path / "x_Instance.xml"
    p.write_text("<a>\n<in-rbi-rep:AggregateNumberOfStaffMembers contextRef='asof_20260930_DomesticMember' unitRef='PURE' "
                 "decimals='2'>11887.55</in-rbi-rep:AggregateNumberOfStaffMembers>\n</a>\n", encoding="utf-8")
    assert sl._fact_on_line(str(p), "2") == ("AggregateNumberOfStaffMembers", "asof_20260930_DomesticMember", "11887.55")
    assert sl._fact_on_line(str(p), "1") is None and sl._fact_on_line(str(p), "x") is None and sl._fact_on_line(str(p), 99) is None


def _meta(dims):
    return NS(reported=NS(ctx_dims=lambda c: dims))


def _cols(*names):
    return [NS(column=n) for n in names]


def test_region_member_names_the_column_and_no_region_is_global():
    cols = _cols("DOMESTIC", "OVERSEAS", "GLOBAL")
    assert [a.column for a in sl._by_region(cols, _meta({"RegionOfBusinessAxis": "DomesticMember"}), "c")] == ["DOMESTIC"]
    assert [a.column for a in sl._by_region(cols, _meta({"RegionOfBusinessAxis": "OverseasMember"}), "c")] == ["OVERSEAS"]
    assert [a.column for a in sl._by_region(cols, _meta({"StaffMembersAxis": "CEOsMember"}), "c")] == ["GLOBAL"]
    assert len(sl._by_region(_cols("A", "B"), _meta({}), "c")) == 2          # columns that are not regions are never narrowed


def test_apply_fills_the_table_info_and_says_what_the_table_holds(monkeypatch):
    loc = {"table": "T1", "column": "DOMESTIC", "row_label": "Total Number of Staff", "cell": "DOMESTIC (CODE = 1000)",
           "context": "RegionOfBusinessAxis: DomesticMember", "state": "GUESS", "held": 11876, "candidates": 1}
    monkeypatch.setattr(sl, "locate_all", lambda *a, **k: {0: loc})
    errs = [{"actualValue": "11887.55", "explanation": "Whole number needed. For example, enter a value like 1000. Fix it.", "table_info": {"validation_error": "v"}},
            {"actualValue": "1", "explanation": "Other."}]
    out = sl.apply(errs, "f.html", "repo")
    ti = out[0]["table_info"]
    assert (ti["db_table_name"], ti["row_label"], ti["cell_code"], ti["validation_error"]) == ("T1", "Total Number of Staff", "DOMESTIC (CODE = 1000)", "v")
    assert out[0]["explanation"] == "Whole number needed. Fix it. **The return has 11,887.55; the table holds 11,876 in T1.DOMESTIC.**"
    assert out[1]["explanation"] == "Other." and "table_info" not in out[1]       # an error that cannot be placed is left alone


def test_nothing_is_located_for_an_excel_return_or_without_a_repository(monkeypatch):
    assert sl.locate_all([], "f.html", "repo") == {}
    assert sl.locate_all([{"line_no": 1}], "f.html", None) == {}


def test_workbook_cell_wording(monkeypatch):
    base = {"table": "Sheet1", "column": "C7", "row_label": "", "cell": "C7", "context": "", "held": None, "candidates": 1, "excel": True}
    errs = lambda: [{"actualValue": "abc", "explanation": "Bad."}]
    monkeypatch.setattr(sl, "locate_all", lambda *a, **k: {0: {**base, "state": "CONFIRMED", "template": False}})
    assert sl.apply(errs(), "f", "r")[0]["explanation"] == "Bad. **The return has abc; the cell holds abc in Sheet1!C7.**"
    monkeypatch.setattr(sl, "locate_all", lambda *a, **k: {0: {**base, "state": "UNCONFIRMED", "template": True}})
    assert sl.apply(errs(), "f", "r")[0]["explanation"] == "Bad. **The return has abc; this item is reported at Sheet1!C7.**"
    monkeypatch.setattr(sl, "locate_all", lambda *a, **k: {0: {**base, "state": "UNCONFIRMED", "template": False, "candidates": 2, "cell": "C7 / D7"}})
    assert sl.apply(errs(), "f", "r")[0]["explanation"].endswith("**The return has abc. Check Sheet1: C7 / D7.**")


def test_a_cell_the_error_file_already_named_is_kept(monkeypatch):
    monkeypatch.setattr(sl, "locate_all", lambda *a, **k: {0: {"table": "T", "column": "C", "row_label": "", "cell": "C", "context": "",
                                                              "state": "CONFIRMED", "held": None, "candidates": 1, "excel": False, "template": False}})
    errs = [{"actualValue": "1", "explanation": "x", "table_info": {"db_table_name": "Own", "cell_code": "A1"}}]
    assert sl.apply(errs, "f", "r")[0]["explanation"] == "x" and errs[0]["table_info"]["db_table_name"] == "Own"


def test_a_context_error_is_traced_to_the_items_that_use_the_context(tmp_path):
    p = tmp_path / "x_Instance.xml"
    lines = ["<r>", "<xbrli:context id='c1'>", "<xbrli:entity>", "<xbrli:segment>", "</xbrli:segment>", "</xbrli:entity>", "</xbrli:context>",
             "<xbrli:context id='c2'>", "<xbrli:entity/>", "</xbrli:context>",
             "<rbi:Items contextRef='c1' unitRef='PURE'>5</rbi:Items>", "<rbi:Other contextRef='c2'>7</rbi:Other>", "</r>", ""]
    p.write_text(chr(10).join(lines), encoding="utf-8")
    assert sl._context_at_line(str(p), 5) == "c1" and sl._context_at_line(str(p), 11) is None
    assert sl._facts_of_context(str(p), "c1") == [("Items", "c1", "5")]


def test_context_error_sentence(monkeypatch):
    loc = {"table": "S", "column": "C7", "row_label": "", "cell": "S!C7 / S!D7", "context": "ctx9", "state": "CONTEXT", "held": None,
           "candidates": 2, "excel": True, "template": True}
    monkeypatch.setattr(sl, "locate_all", lambda *a, **k: {0: loc})
    out = sl.apply([{"actualValue": "xbrli:segment", "explanation": "Bad."}], "f", "r")
    assert out[0]["explanation"] == "Bad. **The empty segment is in context ctx9, used by the item(s) reported at S!C7 / S!D7.**"
