# auth_service.py — User → Department → Allowed FormIds lookup.
#
# Flow:
#   1. Parse XML_User.xml  : LoginId  → DeptId
#   2. Parse XML_Dept.xml  : DeptId   → pipe-separated FormIds  (e.g. "2001|2007|2035")
#   3. Return set[str] of allowed FormIds for the user.
#
# Returns:
#   None         — user not found in XML_User.xml (caller should deny access)
#   set[str]     — allowed FormId strings (may be empty if dept has no Forms)
#
# Results are TTL-cached per login_id (default 1 hour) to avoid repeated XML reads.
#
# Attribute names can be overridden via environment variables if your XML schema differs:
#   XML_USER_LOGIN_ATTR  (default: "LoginId")   — attribute holding the login identifier
#   XML_USER_DEPT_ATTR   (default: "DeptId")    — attribute holding the department ID

from __future__ import annotations

import logging
import os
import time

from backend import version_config
from backend.config import (
    APP_DB_ADMIN_ROLE_ID,
    _db_path,
    returns_xml_path,
    xml_dept_path,
    xml_user_path,
    xml_role_access_path,
    xml_option_path,
)
from backend.tools.xml_loader import load_xml_tree

# 6.0's Department.xml uses different attribute names than 5.5's XML_Dept.xml
# (Id/ReturnId/NXReturnId instead of DeptId/Forms/NXForms) — same two-step
# LoginId -> Dept -> allowed-FormIds flow, just different raw attribute names.
_DEPT_ID_ATTR:    str = "Id" if version_config.IS_V6 else "DeptId"
_DEPT_FORMS_ATTR: str = "ReturnId" if version_config.IS_V6 else "Forms"
# Non-XBRL returns live in a second, separate access list on the same
# department row. Env-overridable for the same reason the attrs below are.
_DEPT_NX_FORMS_ATTR: str = os.getenv(
    "XML_DEPT_NX_FORMS_ATTR", "NXReturnId" if version_config.IS_V6 else "NXForms"
)
# Verified against real data: 5.5's XML_Dept.xml (D:\RepoCore_5.5\DataBase\
# XML_Dept.xml) joins Forms/NXForms with "|" ("1001|1002|..."); 6.0's real
# Department.xml (D:\Repo6.0\1001\DataBase\Department.xml) joins ReturnId/
# NXReturnId with "," ("2029,4089,4070"). Splitting a comma-joined 6.0 value
# on "|" (no pipes present) previously returned the WHOLE string as a single
# bogus form id, so no real 6.0 form id ever matched -- every 6.0 allowed-
# forms/allowed-actions check silently denied access. Env-overridable for
# the same reason the attribute names above are.
_DEPT_FORMS_DELIM: str = os.getenv(
    "XML_DEPT_FORMS_DELIM", "," if version_config.IS_V6 else "|"
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configurable attribute names
# ---------------------------------------------------------------------------
_USER_LOGIN_ATTR: str = os.getenv("XML_USER_LOGIN_ATTR", "LoginId")
_USER_DEPT_ATTR:  str = os.getenv("XML_USER_DEPT_ATTR",  "DepartmentId")
_USER_ROLE_ATTR:  str = os.getenv("XML_USER_ROLE_ATTR",  "RoleId")

# TTL in seconds — override via AUTH_TTL_SEC env var (default 1 hour)
_AUTH_TTL: float = float(os.getenv("AUTH_TTL_SEC", "3600"))

# Enable or disable authorization checks entirely. Defaults to true.
AUTHORIZATION_ENABLED: bool = os.getenv("AUTHORIZATION_ENABLED", "true").lower() == "true"

# { (tenant_id, login_id): (result, monotonic_ts, xml_mtime) }
#
# tenant_id is folded into the key because APP_VERSION=6.0 login_ids are not
# proven globally unique across tenants anywhere in this codebase or its
# XML schemas — two different tenants' users could share a login_id, and a
# bare login_id key would let tenant B's request return tenant A's cached
# permission set. Under 5.5, version_config.get_active_tenant_id() is
# always None, so every entry gets the same constant prefix — byte-for-byte
# the same bucketing as a bare login_id key.
_cache: dict[tuple[str | None, str], tuple[set[str] | None, float, float]] = {}

# Same shape as _cache, for the non-XBRL (NXForms) access list — kept
# separate so the two lists can never be confused for one another.
_nx_cache: dict[tuple[str | None, str], tuple[set[str] | None, float, float]] = {}

# Per-(tenant_id, login_id) cache for role-based CreateInstance access.
_create_cache: dict[tuple[str | None, str], tuple[bool, float]] = {}


def _cache_key(login_id: str) -> tuple[str | None, str]:
    return (version_config.get_active_tenant_id(), login_id)


def _auth_xml_mtime() -> float:
    """Return the max mtime of XML_User.xml and XML_Dept.xml.

    If either file changes, the auth cache is considered stale regardless of TTL.
    """
    mtime = 0.0
    for path in (xml_user_path(), xml_dept_path()):
        try:
            mtime = max(mtime, os.path.getmtime(path))
        except OSError as exc:
            logger.warning("[AUTH] Could not stat auth XML file %s: %s", path, exc)
    return mtime


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_allowed_form_ids(login_id: str) -> set[str] | None:
    """Return the set of FormIds this user may access.

    Parameters
    ----------
    login_id:
        The login identifier sent from the .NET application (``loginId`` URL param).

    Returns
    -------
    ``None``
        User was not found in XML_User.xml — caller should deny access.
    ``set[str]``
        Set of FormId strings the user's department is allowed to access.
        An empty set means the department exists but has no forms assigned.
    """
    if not AUTHORIZATION_ENABLED:
        logger.debug(
            "[AUTH_BYPASS] Authorization disabled by AUTHORIZATION_ENABLED=false — allowing all forms for login_id=%r",
            login_id,
        )
        return None

    clean = login_id.strip()
    if not clean:
        return None

    current_mtime = _auth_xml_mtime()
    key = _cache_key(clean)
    entry = _cache.get(key)
    if entry:
        result, ts, cached_mtime = entry
        if current_mtime != cached_mtime:
            logger.info(
                "[AUTH_CACHE] XML_User.xml or XML_Dept.xml changed on disk — "
                "invalidating cache for login_id=%r", clean,
            )
        elif (time.monotonic() - ts) < _AUTH_TTL:
            return result

    result = _lookup(clean)
    _cache[key] = (result, time.monotonic(), current_mtime)
    logger.info(
        "[AUTH_CACHE] login_id=%r result=%s",
        clean,
        f"{len(result)} forms" if result is not None else "NOT FOUND",
    )
    return result


def get_allowed_nx_form_ids(login_id: str) -> set[str] | None:
    """The NON-XBRL counterpart of get_allowed_form_ids.

    A department's access list is split across two attributes in
    XML_Dept.xml — Forms (XBRL) and NXForms (non-XBRL) — but every existing
    caller of get_allowed_form_ids (instance generation, report lookup,
    ...) deals exclusively in XBRL forms, so that function reads Forms only
    and must keep doing so. This is added alongside it rather than folded
    into it, so no existing caller's allowed set silently widens.

    Same contract as get_allowed_form_ids: None means "not found / auth
    disabled" (caller decides), a set (possibly empty) otherwise.
    """
    if not AUTHORIZATION_ENABLED:
        return None
    clean = login_id.strip()
    if not clean:
        return None

    current_mtime = _auth_xml_mtime()
    key = _cache_key(clean)
    entry = _nx_cache.get(key)
    if entry:
        result, ts, cached_mtime = entry
        if current_mtime == cached_mtime and (time.monotonic() - ts) < _AUTH_TTL:
            return result

    result = _lookup(clean, forms_attr=_DEPT_NX_FORMS_ATTR)
    _nx_cache[key] = (result, time.monotonic(), current_mtime)
    return result


def invalidate(login_id: str) -> None:
    """Remove a cached entry so the next request re-reads the XML."""
    _cache.pop(_cache_key(login_id.strip()), None)
    _nx_cache.pop(_cache_key(login_id.strip()), None)


# ---------------------------------------------------------------------------
# Internal lookup
# ---------------------------------------------------------------------------

def _is_admin_role(role_id: str | None) -> bool:
    """True when *role_id* is the admin RoleId configured in .env
    (APP_DB_ADMIN_ROLE_ID — the same variable the DB Q&A admin check uses)."""
    admin = (os.getenv("APP_DB_ADMIN_ROLE_ID") or APP_DB_ADMIN_ROLE_ID or "").strip()
    return bool(admin) and (role_id or "").strip() == admin


def _all_return_ids(non_xbrl: bool) -> set[str]:
    """Every return Id in the repo's return master: Returns.xml (XBRL) or
    NonXBRLReturns.xml (non-XBRL; NonXBRLReturn.xml on 6.0)."""
    if non_xbrl:
        path = _db_path("NonXBRLReturn.xml" if version_config.IS_V6 else "NonXBRLReturns.xml")
        name = os.path.basename(path)
    else:
        path, name = returns_xml_path(), os.path.basename(returns_xml_path())
    root = load_xml_tree(path, name)
    if root is None:
        logger.warning("[AUTH] admin: cannot load %s — no returns resolved", path)
        return set()
    # 5.5's return masters hold <Return Id=...> elements; 6.0's (Return.xml, NonXBRLReturn.xml) hold <Row Id=...>. Read either, or the
    # admin of a 6.0 repo would get no returns at all and be refused every report.
    return {r.attrib.get("Id", "").strip() for r in root.iter() if r.tag in ("Return", "Row") and r.attrib.get("Id", "").strip()}


def _lookup(login_id: str, forms_attr: str | None = None) -> set[str] | None:
    """Read XML files and resolve allowed FormIds. Not cached — use get_allowed_form_ids.

    *forms_attr* names the department XML attribute holding the delimited
    access list (_DEPT_FORMS_DELIM-joined — "|" on 5.5, "," on 6.0); defaults
    to _DEPT_FORMS_ATTR (the XBRL forms list). Pass _DEPT_NX_FORMS_ATTR to
    resolve the non-XBRL list instead — see get_allowed_nx_form_ids.
    """
    forms_attr = forms_attr or _DEPT_FORMS_ATTR
    # ── Step 1: resolve DepartmentId from XML_User.xml ──────────────────────
    user_root = load_xml_tree(xml_user_path(), "XML_User.xml")
    if user_root is None:
        logger.error(
            "[AUTH] Cannot load XML_User.xml (path=%s) — denying all access", xml_user_path()
        )
        return None

    login_lower = login_id.lower()
    dept_id: str | None = None

    for el in user_root.findall("Row"):
        if el.attrib.get(_USER_LOGIN_ATTR, "").strip().lower() == login_lower:
            dept_id = el.attrib.get(_USER_DEPT_ATTR, "").strip()
            logger.info(
                "[AUTH] Step 1 | LoginId: %r  →  DepartmentId (attr=%r): %r",
                login_id, _USER_DEPT_ATTR, dept_id,
            )
            # The admin role sees every return: the department's list (or the
            # lack of a department / list) is not consulted for them.
            if _is_admin_role(el.attrib.get(_USER_ROLE_ATTR, "")):
                form_ids = _all_return_ids(forms_attr == _DEPT_NX_FORMS_ATTR)
                logger.info(
                    "[AUTH] SUMMARY | LoginId: %r has admin RoleId — all returns allowed (%d forms)",
                    login_id, len(form_ids),
                )
                return form_ids
            break

    if dept_id is None:
        logger.warning(
            "[AUTH] Step 1 FAILED | LoginId %r not found in XML_User.xml "
            "(looking for attr=%r)",
            login_id, _USER_LOGIN_ATTR,
        )
        return None

    if not dept_id:
        logger.error(
            "[AUTH] Step 1 FAILED | LoginId %r found but attr %r is empty. "
            "Check XML_USER_DEPT_ATTR env var (current=%r). "
            "Possible values: 'DepartmentId', 'DeptId'",
            login_id, _USER_DEPT_ATTR, _USER_DEPT_ATTR,
        )
        return set()  # deny rather than allow

    # ── Step 2: resolve Forms from XML_Dept.xml ─────────────────────────────
    dept_root = load_xml_tree(xml_dept_path(), "XML_Dept.xml")
    if dept_root is None:
        logger.error(
            "[AUTH] Step 2 FAILED | Cannot load XML_Dept.xml (path=%s) — "
            "denying access for LoginId=%r",
            xml_dept_path(), login_id,
        )
        return None

    for el in dept_root.findall("Row"):
        if el.attrib.get(_DEPT_ID_ATTR, "").strip() == dept_id:
            forms_raw = el.attrib.get(forms_attr, "")
            form_ids = {f.strip() for f in forms_raw.split(_DEPT_FORMS_DELIM) if f.strip()}
            logger.info(
                "[AUTH] SUMMARY | LoginId: %r | DepartmentId: %r | "
                "Allowed FormIds: %d forms loaded | Sample (first 5): %s",
                login_id, dept_id, len(form_ids), sorted(form_ids)[:5],
            )
            return form_ids

    logger.warning(
        "[AUTH] Step 2 FAILED | DepartmentId %r not found in XML_Dept.xml "
        "for LoginId=%r",
        dept_id, login_id,
    )
    return set()  # user exists but dept entry is missing → no access


# ---------------------------------------------------------------------------
# Role-based access: CreateInstance
# ---------------------------------------------------------------------------

def get_user_role_id(login_id: str) -> str | None:
    """Return the RoleId for the given login_id from XML_User.xml.

    Returns
    -------
    ``str``
        The RoleId attribute value for the matched user row.
    ``None``
        User not found or XML unavailable.
    """
    user_root = load_xml_tree(xml_user_path(), "XML_User.xml")
    if user_root is None:
        logger.error(
            "[AUTH_ROLE] Cannot load XML_User.xml (path=%s) — cannot resolve RoleId",
            xml_user_path(),
        )
        return None

    login_lower = login_id.strip().lower()
    for el in user_root.findall("Row"):
        if el.attrib.get(_USER_LOGIN_ATTR, "").strip().lower() == login_lower:
            role_id = el.attrib.get(_USER_ROLE_ATTR, "").strip()
            logger.debug("[AUTH_ROLE] login_id=%r → role_id=%r", login_id, role_id)
            return role_id if role_id else None

    logger.warning(
        "[AUTH_ROLE] login_id=%r not found in XML_User.xml (attr=%s)",
        login_id, _USER_LOGIN_ATTR,
    )
    return None


def load_role_access_xml():
    """Load and return the root element of XML_RoleAccess.xml."""
    return load_xml_tree(xml_role_access_path(), "XML_RoleAccess.xml")


def _option_parent_map() -> dict[str, str]:
    """6.0 only: {OptionId: ParentOptionId} from Option.xml, for the
    ancestor-permission walk below."""
    root = load_xml_tree(xml_option_path(), "Option.xml")
    if root is None:
        return {}
    return {
        el.attrib.get("Id", "").strip(): el.attrib.get("ParentOptionId", "").strip()
        for el in root.findall("Row")
        if el.attrib.get("Id", "").strip()
    }


def _role_access_has_new(root, role_id: str, option_id: str) -> str | None:
    """Return the raw HasNew value for (role_id, option_id) in RoleAccess.xml,
    or None if no such row exists."""
    for el in root.findall("Row"):
        if (
            el.attrib.get("RoleId", "").strip() == role_id
            and el.attrib.get("OptionId", "").strip() == option_id
        ):
            return el.attrib.get("HasNew", "false").strip().lower()
    return None


def validate_create_instance_access(role_id: str) -> bool:
    """Return True if the role is permitted to create instances.

    Looks for a ``<Row>`` in RoleAccess.xml where ``RoleId`` == *role_id*,
    ``OptionId`` == the CreateInstance option for the active version, and
    ``HasNew`` == ``"true"``.

    5.5 identifies the option by the literal string ``"CreateInstance"``.

    6.0 uses a numeric OptionId instead — confirmed as ``"19"`` ("XBRL
    Generation") from the .NET side's
    ``[RequirePermission(19, PermissionType.New)]`` on
    ``CreateInstanceController.GenerateReportDB``. 6.0's RoleAccess.xml can
    grant access at a PARENT option instead of the leaf (confirmed against
    real tenant data: RoleId 101 has an explicit row for OptionId 18
    "Instance Generation", option 19's parent, but none for 19 itself) — so
    for 6.0 this walks up Option.xml's ParentOptionId chain from 19 until it
    finds an explicit RoleAccess row, and uses that row's HasNew. This
    mirrors how the option menu is grouped (Instance Generation > XBRL
    Generation / Non-XBRL Generation / SDMX Generation) — access granted at
    the group level is treated as covering its children.

    This is a UX-level pre-check only; the .NET API enforces the real
    permission server-side regardless, so a stale/incorrect value here
    fails safe (denies), not open.

    Returns False if the XML is unavailable, or no row is found for the
    option or any of its ancestors, or the closest matching row's ``HasNew``
    is not ``"true"``.
    """
    root = load_role_access_xml()
    if root is None:
        logger.error(
            "[AUTH_ROLE] Cannot load XML_RoleAccess.xml — denying CreateInstance for role_id=%r",
            role_id,
        )
        return False

    if not version_config.IS_V6:
        has_new = _role_access_has_new(root, role_id, "CreateInstance")
        allowed = has_new == "true"
        logger.info(
            "[AUTH_ROLE] role_id=%r CreateInstance HasNew=%r → allowed=%s",
            role_id, has_new, allowed,
        )
        if has_new is None:
            logger.warning(
                "[AUTH_ROLE] No CreateInstance row found in XML_RoleAccess.xml for role_id=%r",
                role_id,
            )
        return allowed

    parent_map = _option_parent_map()
    option_id = "19"
    visited: set[str] = set()
    while option_id and option_id not in visited:
        visited.add(option_id)
        has_new = _role_access_has_new(root, role_id, option_id)
        if has_new is not None:
            allowed = has_new == "true"
            logger.info(
                "[AUTH_ROLE] role_id=%r OptionId=%r (checked from leaf OptionId=19) HasNew=%r → allowed=%s",
                role_id, option_id, has_new, allowed,
            )
            return allowed
        option_id = parent_map.get(option_id, "")

    logger.warning(
        "[AUTH_ROLE] No RoleAccess row found for role_id=%r on OptionId=19 or any ancestor",
        role_id,
    )
    return False


def can_generate_instance(login_id: str) -> bool:
    """Return True if the user has permission to generate report instances.

    Resolves: ``login_id`` → ``RoleId`` (XML_User.xml)
                           → ``HasNew`` for ``OptionId=CreateInstance`` (XML_RoleAccess.xml)

    Results are TTL-cached per login_id (same TTL as department access).
    Returns False on any lookup failure (user not found, XML missing, no access row).
    """
    if not AUTHORIZATION_ENABLED:
        logger.debug(
            "[AUTH_BYPASS] Authorization disabled by AUTHORIZATION_ENABLED=false — allowing report generation for login_id=%r",
            login_id,
        )
        return True

    clean = login_id.strip()
    if not clean:
        return False

    key = _cache_key(clean)
    entry = _create_cache.get(key)
    if entry and (time.monotonic() - entry[1]) < _AUTH_TTL:
        logger.debug("[AUTH_ROLE] cache hit login_id=%r can_generate=%s", clean, entry[0])
        return entry[0]

    role_id = get_user_role_id(clean)
    if role_id is None:
        result = False
    else:
        result = validate_create_instance_access(role_id)

    _create_cache[key] = (result, time.monotonic())
    logger.info(
        "[AUTH_ROLE] login_id=%r role_id=%r can_generate_instance=%s",
        clean, role_id, result,
    )
    return result


def invalidate_role_cache(login_id: str) -> None:
    """Remove a cached role-access entry so the next request re-reads the XML."""
    _create_cache.pop(_cache_key(login_id.strip()), None)
