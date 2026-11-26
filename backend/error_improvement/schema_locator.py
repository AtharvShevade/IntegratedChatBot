"""Where an XBRL schema error lives: a database table (database return) or a workbook cell (any other return).

A schema error (cvc-datatype-valid ... 'is not a valid value for integer') names the instance file and the line of the
offending fact. That line holds the item (element) and its context, which is the same (concept, context) pair a formula
error's operand has, so the same lookup finds its location: table, column, row key and what the table holds there, or
sheet, cell and what the workbook holds there.

Nothing is invented: a line that cannot be read, or an item the return's metadata does not place, is left as it was (the
error keeps its ordinary explanation). An error whose table_info the error file already filled is not overwritten.
"""
from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)

_EXAMPLE = re.compile(r"\s*For example, enter a value like [^.]*\.")
_FACT = re.compile(r"<(?:[\w.-]+:)?([\w.-]+)\b[^>]*?\bcontextRef\s*=\s*['\"]([^'\"]+)['\"][^>]*>([^<]*)<", re.IGNORECASE)


def _fact_on_line(instance_path: str, line_no) -> tuple[str, str, str] | None:
    """(element local name, context id, reported text) of the fact on that 1-based line of the instance, or None."""
    try:
        n = int(str(line_no).strip())
        with open(instance_path, encoding="utf-8", errors="replace", newline="\n") as fh:
            for i, line in enumerate(fh, 1):
                if i == n:
                    m = _FACT.search(line)
                    return (m.group(1), m.group(2), m.group(3).strip()) if m else None
    except (OSError, ValueError):
        pass
    return None


_CONTEXT_OPEN = re.compile(r"<(?:[\w.-]+:)?context\b[^>]*?\bid\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)


def _context_at_line(instance_path: str, line_no) -> str | None:
    """Id of the context element that encloses that 1-based line (for an error about the context itself, e.g. an empty segment)."""
    try:
        n = int(str(line_no).strip())
        cur = None
        with open(instance_path, encoding="utf-8", errors="replace", newline="\n") as fh:
            for i, line in enumerate(fh, 1):
                if i > n:
                    break
                m = _CONTEXT_OPEN.search(line)
                if m:
                    cur = m.group(1)
                if "</xbrli:context>" in line and i < n:
                    cur = None
        return cur
    except (OSError, ValueError):
        return None


def _facts_of_context(instance_path: str, ctx_id: str, limit: int = 3) -> list[tuple[str, str, str]]:
    """The first few facts (element, context, text) that use this context."""
    out: list[tuple[str, str, str]] = []
    needle = ctx_id
    try:
        with open(instance_path, encoding="utf-8", errors="replace", newline="\n") as fh:
            for line in fh:
                if needle not in line:
                    continue
                for m in _FACT.finditer(line):
                    if m.group(2) == ctx_id:
                        out.append((m.group(1), ctx_id, m.group(3).strip()))
                        if len(out) >= limit:
                            return out
    except OSError:
        pass
    return out


def _instance_for(err: dict, error_file: str) -> str | None:
    from . import reported_facts as rf
    p = rf.instance_path(error_file)
    if p:
        return p
    name = os.path.basename(str(err.get("filename") or ""))
    cand = os.path.join(os.path.dirname(error_file), name) if name else ""
    return cand if cand and os.path.isfile(cand) else None


def _members(meta, ctx_id: str) -> str:
    dims = meta.reported.ctx_dims(ctx_id) if getattr(meta, "reported", None) else None
    if not dims:
        return ""
    return ", ".join(f"{k}: {v}" for k, v in dims.items())


_REGION = (("domestic", ("DOM",)), ("overseas", ("OVER", "OVR")), ("global", ("GLOBAL", "GLB")))


def _by_region(addrs: list, meta, ctx_id: str) -> list:
    """Candidate columns that differ only by region (domestic / overseas / global) are narrowed by the context: its
    region member names the column, and a context with no region is the global figure. Narrowed only to exactly one."""
    if len(addrs) < 2:
        return addrs
    dims = (meta.reported.ctx_dims(ctx_id) if getattr(meta, "reported", None) else None) or {}
    member = next((str(v).lower() for k, v in dims.items() if "region" in str(k).lower()), "")
    want = next((w for w, _p in _REGION if member and w in member), "" if member else "global")
    prefixes = dict(_REGION).get(want)
    if not prefixes:
        return addrs
    hit = [a for a in addrs if str(a.column).upper().startswith(prefixes)]
    return hit if len(hit) == 1 else addrs


def _workbook(meta, folder: str, error_file: str):
    """The workbook the location is read from, chosen exactly as the formula-error explanation chooses it: the filed workbook
    when the run's upload is found (the Excel approach, unchanged); else, for a database return, no workbook (the cell is
    read from the table); else the return's blank template (labels only)."""
    from . import db_return as dbr, match_upload as mu
    from .workbook import EmptyWorkbook, Workbook, pick_template
    up = mu.match_upload(folder, error_file)
    if up:
        return Workbook(up)
    if dbr.enabled() and dbr.return_kind(meta) is False:
        return EmptyWorkbook()
    return pick_template(meta, folder) or EmptyWorkbook()


def _context_error(meta, wb, fa, inst, err) -> dict | None:
    """An error about a context (not a fact): the items that use the context say where it is reported."""
    ctx_id = _context_at_line(inst, err.get("line_no")) if inst else None
    facts = _facts_of_context(inst, ctx_id) if ctx_id else []
    cells, first, template = [], None, False
    for element, cid, text in facts:
        res = fa.resolve_fact(meta, wb, element, cid, text)
        if res is None or not res.addresses:
            continue
        a = res.addresses[0]
        is_db = bool(getattr(a, "is_db", False))
        first = first or (a.table if is_db else a.sheet, a.column if is_db else a.a1, is_db)
        cells.append(f"{a.table}.{a.column}" if is_db else f"{a.sheet}!{a.a1}")
        template = template or ((not is_db) and bool(getattr(wb, "is_template", False)))
    if not cells:
        return None
    cells = list(dict.fromkeys(cells))
    return {"table": first[0], "column": first[1], "row_label": "", "cell": " / ".join(cells), "context": ctx_id,
            "state": "CONTEXT", "held": None, "candidates": len(cells), "excel": not first[2], "template": template}


def locate_all(errors: list[dict], error_file: str, repo: str | None) -> dict[int, dict]:
    """{index in errors: {"table", "column", "row_label", "cell", "context", "state", "held", "candidates", "excel"}} for the schema
    errors whose failing item can be placed: in a database table (database return) or at a workbook cell (any other return)."""
    out: dict[int, dict] = {}
    try:
        from . import cell_locator as cl, explain as ex, fact_address as fa, reported_facts as rf, table_titles as tt
        if not errors or not error_file:
            return out
        form = ex.form_of(error_file, repo)
        folder = ex.metadata_folder(repo, form) if form else None
        if not folder:
            return out
        meta = cl.load_form_folder(folder, form)
        meta.reported = rf.load(error_file)
        meta.table_titles = tt.load(os.path.join(folder, "Taxonomy"))
        meta.layout_ranges = tt.layout_ranges(meta)
        wb = _workbook(meta, folder, error_file)
        try:
            wb.table_titles, wb.layout_ranges = meta.table_titles, meta.layout_ranges
        except AttributeError:
            pass
        for i, err in enumerate(errors):
            inst = _instance_for(err, error_file)
            fact = _fact_on_line(inst, err.get("line_no")) if inst else None
            if not fact:
                got = _context_error(meta, wb, fa, inst, err)
                if got:
                    out[i] = got
                continue
            element, ctx_id, text = fact
            res = fa.resolve_fact(meta, wb, element, ctx_id, text)
            if res is None or not res.addresses:
                continue
            is_db = bool(getattr(res.addresses[0], "is_db", False))
            addrs = _by_region(res.addresses, meta, ctx_id) if is_db else list(res.addresses)
            best = addrs[0]
            if is_db:
                table, column, label, cell = best.table, best.column, (best.row_label or "").strip(), " / ".join(dict.fromkeys(a.a1 for a in addrs))
                held = best.db_value if best.state == "differs" else None
            else:
                table, column = best.sheet, best.a1
                label = (fa._mapping_label(meta, best.layout_id, best.cell_code, best.sheet) or "").strip()
                cell = " / ".join(dict.fromkeys(a.a1 for a in addrs))
                held = best.workbook_value if res.status != "CONFIRMED" and not getattr(wb, "is_template", False) else None
            out[i] = {"table": table, "column": column, "row_label": label, "cell": cell, "context": _members(meta, ctx_id),
                      "state": res.status, "held": held, "candidates": len(addrs), "excel": not is_db,
                      "template": (not is_db) and bool(getattr(wb, "is_template", False))}
    except Exception as exc:                            # noqa: BLE001 - location is extra; the error keeps its explanation
        logger.warning("[schema_locator] not located: %s", exc)
    return out


def _num(x) -> str:
    try:
        return f"{float(x):,.2f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(x)


def apply(errors: list[dict], error_file: str, repo: str | None = None) -> list[dict]:
    """Fill each error's table_info (table, row, cell, context) and add one sentence to its explanation, in place."""
    if repo is None:
        from . import adapter
        repo = adapter._repo_root()
    found = locate_all(errors, error_file, repo)
    for i, loc in found.items():
        err = errors[i]
        ti = dict(err.get("table_info") or {})
        if ti.get("db_table_name") or ti.get("cell_code"):      # the error file already named the cell: keep it
            continue
        ti.update(db_table_name=loc["table"], row_label=loc["row_label"] or ti.get("row_label", ""),
                  cell_code=loc["cell"], context=loc["context"] or ti.get("context", ""),
                  location_kind="sheet" if loc.get("excel") else "table")
        err["table_info"] = ti
        filed = _num(err.get("actualValue") or "")
        where = f"{loc['table']}!{loc['column']}" if loc.get("excel") else f"{loc['table']}.{loc['column']}"
        if loc["state"] == "CONTEXT":                    # the error is about the context, not a value: say which items use it
            sentence = f"The empty segment is in context {loc['context']}, used by the item(s) reported at {loc['cell']}."
        elif loc.get("template") and loc["candidates"] == 1:     # no filed workbook: the template only says where the item goes
            sentence = f"The return has {filed}; this item is reported at {where}."
        elif loc.get("template"):
            sentence = f"The return has {filed}. Check {loc['table']}: {loc['cell']}."
        elif loc["state"] == "CONFIRMED":                 # the table (or cell) holds what the return has
            sentence = f"The return has {filed}; the {'cell' if loc.get('excel') else 'table'} holds {filed} in {where}."
        elif loc["candidates"] > 1:                      # which one it is depends on the context: name them, do not pick
            sentence = f"The return has {filed}. Check {loc['table']}: {loc['cell']}."
        elif loc["held"] is not None:
            sentence = f"The return has {filed}; the {'cell' if loc.get('excel') else 'table'} holds {_num(loc['held'])} in {where}."
        else:
            sentence = f"The return has {filed}. Check {where} (not confirmed)."
        base = _EXAMPLE.sub("", err.get("explanation") or "").rstrip()      # the generic example line is dropped once the cell is named
        err["explanation"] = f"{base} **{sentence}**".strip()                # the location line is shown in bold
        err["location"] = {k: loc[k] for k in ("table", "column", "state")}
    return errors
