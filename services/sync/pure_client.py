"""Pure (Elsevier) API client + record transform.

Vendored from the standalone pure_export.py exporter; same output schema
(see data/DATA_FORMAT.md). Stdlib only. The API key is never stored here -
it is passed in by the caller from the environment.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from html import unescape
from typing import Any, Dict, Iterable, List, Optional

TAG_RE = re.compile(r"<[^>]+>")
DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"'<>()]+")

# --------------------------------------------------------------------------- HTTP
_ctx: Optional[ssl.SSLContext] = None


def get_context() -> ssl.SSLContext:
    global _ctx
    if _ctx is None:
        _ctx = ssl.create_default_context()
    return _ctx


def api_get(base: str, key: str, path: str, params: Dict[str, Any] = None,
            retries: int = 5, timeout: int = 60) -> Dict[str, Any]:
    q = {k: v for k, v in (params or {}).items() if v is not None}
    url = f"{base.rstrip('/')}{path}"
    if q:
        url += "?" + urllib.parse.urlencode(q)
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "api-key": key,
                "accept": "application/json",
                "user-agent": "pure-export/1.0",
            })
            with urllib.request.urlopen(req, timeout=timeout, context=get_context()) as r:
                body = r.read()
                if not body:
                    return {}
                return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}"
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 30))
                continue
            raise RuntimeError(f"{url} -> {last_err}")
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = str(e)
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"{url} failed after {retries} attempts: {last_err}")


def paginate(base: str, key: str, endpoint: str, size: int, start: int = 0,
            limit: Optional[int] = None, params: Dict[str, Any] = None) -> Iterable[Dict[str, Any]]:
    offset = start
    fetched = 0
    while True:
        batch = api_get(base, key, endpoint,
                        {"size": size, "offset": offset, **(params or {})})
        items = batch.get("items", [])
        if not items:
            break
        for it in items:
            yield it
            fetched += 1
            if limit is not None and fetched >= limit:
                return
        offset += len(items)
        total = batch.get("count")
        if total is not None and offset >= total:
            break


# ------------------------------------------------------------------ lookup maps
def read_cache(cache_dir: Optional[str], name: str):
    if not cache_dir:
        return None
    path = os.path.join(cache_dir, name)
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def write_cache(cache_dir: Optional[str], name: str, data) -> None:
    if not cache_dir:
        return
    os.makedirs(cache_dir, exist_ok=True)
    with open(path := os.path.join(cache_dir, name), "w") as f:
        json.dump(data, f)


def load_organizations(base: str, key: str, cache_dir: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """uuid -> {name, faculty_name, type, uuid}.

    faculty_name is the nearest ancestor of type Faculty (breadth-first over *all* parents).
    Units with no faculty above them (institutes, centres, BVs) get their top-most
    non-University ancestor instead. It is never null: the MCP loader needs a value.
    """
    cached = read_cache(cache_dir, "organizations.json")
    if cached and cached.get("_v") == 2:
        return cached["orgs"]
    raw = {o["uuid"]: o for o in paginate(base, key, "/organizations", size=1000)}

    def label(o: Dict[str, Any]) -> str:
        n = o.get("name") or {}
        return n.get("en_GB") or n.get("en_US") or next(iter(n.values()), "") or ""

    def otype(o: Dict[str, Any]) -> str:
        return ((o.get("type") or {}).get("term") or {}).get("en_GB", "")

    def parents(o: Dict[str, Any]) -> List[str]:
        return [p["uuid"] for p in (o.get("parents") or []) if p.get("uuid") in raw]

    def find_faculty(uuid: str) -> Optional[str]:
        # BFS upward: the closest Faculty wins, whichever parent leads to it
        seen, level = {uuid}, [uuid]
        while level:
            nxt = []
            for u in level:
                for p in parents(raw[u]):
                    if p in seen:
                        continue
                    seen.add(p)
                    if otype(raw[p]).lower() == "faculty":
                        return label(raw[p])
                    nxt.append(p)
            level = nxt
        return None

    def top_unit(uuid: str) -> str:
        # follow first parents to the root, return the last unit that is not the University
        cur, seen, best = uuid, set(), uuid
        while cur in raw and cur not in seen:
            seen.add(cur)
            if otype(raw[cur]).lower() != "university":
                best = cur
            ps = parents(raw[cur])
            cur = ps[0] if ps else None
        return label(raw[best])

    resolved = {}
    for uuid, org in raw.items():
        if otype(org).lower() == "faculty":
            faculty = label(org)
        else:
            faculty = find_faculty(uuid) or top_unit(uuid)
        resolved[uuid] = {
            "uuid": uuid,
            "name": label(org),
            "faculty_name": faculty or label(org) or "Unknown",
            "type": otype(org) or None,
        }
    write_cache(cache_dir, "organizations.json", {"_v": 2, "orgs": resolved})
    return resolved


def load_persons(base: str, key: str, size: int = 1000, cache_dir: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """uuid -> {name, orcid}. One request per 1000 persons (~50 requests for EUR)."""
    cached = read_cache(cache_dir, "persons.json")
    if cached and cached.get("_v") == 2:
        return cached["people"]
    people: Dict[str, Dict[str, Any]] = {}
    for p in paginate(base, key, "/persons", size=size):
        name = p.get("name") or {}
        first, last = name.get("firstName", ""), name.get("lastName", "")
        full = " ".join(x for x in (first, last) if x).strip()
        orcid = p.get("orcid")
        if not orcid:
            for ident in p.get("identifiers", []):
                src = (ident.get("idSource") or "").lower()
                typ = ((ident.get("type") or {}).get("uri", "")).lower()
                if "orcid" in src or "orcid" in typ:
                    orcid = ident.get("id") or ident.get("value")
                    break
        staff = []
        for a in p.get("staffOrganizationAssociations") or []:
            org_uuid = (a.get("organization") or {}).get("uuid")
            if not org_uuid:
                continue
            period = a.get("period") or {}
            staff.append({"org": org_uuid, "start": period.get("startDate"),
                          "end": period.get("endDate"),
                          "primary": bool(a.get("primaryAssociation"))})
        people[p["uuid"]] = {"name": full, "orcid": orcid, "staff": staff}
    write_cache(cache_dir, "persons.json", {"_v": 2, "people": people})
    return people


# ------------------------------------------------------------------- normalisers
TYPE_MAP = {
    "contributiontojournal/article": "journal-article",
    "contributiontojournal/systematicreview": "review-article",
    "contributiontojournal/scientific": "literature-review",
    "contributiontojournal/comment": "comment",
    "contributiontojournal/editorial": "editorial",
    "contributiontojournal/abstract": "conference-abstract",
    "contributiontojournal/shortsurvey": "short-survey",
    "contributiontojournal/conferencearticle": "conference-article",
    "contributiontojournal/book_film_article_review": "book-film-article-review",
    "contributiontojournal/case_note": "case-note",
    "contributiontojournal/special_issue_editing_": "special-issue-editing",
    "contributiontoconference/paper": "conference-paper",
    "contributiontoconference/poster": "poster",
    "contributiontoconference/abstract": "conference-abstract",
    "contributiontoconference/conference_contribution": "conference-contribution",
    "contributiontobookanthology/chapter": "book-chapter",
    "contributiontobookanthology/entry": "encyclopedia-entry",
    "contributiontobookanthology/conference": "conference-proceeding",
    "contributiontobookanthology/foreword": "foreword",
    "bookanthology/book": "book",
    "bookanthology/commissioned": "report",
    "bookanthology/inaugural_speech": "inaugural-speech",
    "bookanthology/book_editing": "book-editing",
    "bookanthology/farewell_speech": "farewell-speech",
    "thesis/doc": "doctoral-thesis",
    "workingpaper/workingpaper": "working-paper",
    "workingpaper/discussionpaper": "discussion-paper",
    "workingpaper/preprint": "preprint",
    "nontextual/website": "website",
    "nontextual/software": "software",
    "nontextual/digitalorvisualproducts": "digital-or-visual-product",
    "nontextual/design": "design",
    "memorandum/research_case": "research-case",
    "memorandum/research_proposal": "research-proposal",
    "memorandum/teaching_case": "teaching-case",
    "othercontribution/other": "other",
}


def normalise_type(type_obj: Dict[str, Any]) -> Optional[str]:
    uri = (type_obj.get("uri") or "").strip("/")
    parts = uri.split("/")
    if len(parts) >= 2:
        key = "/".join(parts[-2:])
        if key in TYPE_MAP:
            return TYPE_MAP[key]
        return key.replace("/", "-").replace("_", "-")
    term = type_obj.get("term", {}).get("en_GB")
    return re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-") if term else None


def iso_language(lang: Dict[str, Any]) -> Optional[str]:
    code = (lang.get("uri") or "").split("/")[-1]
    if not code or code.lower() == "und":
        return None
    return code.split("_")[0].lower()


def clean_text(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        for pref in ("en_GB", "en_US", "en", "nl_NL"):
            if value.get(pref):
                value = value[pref]
                break
        else:
            value = next(iter(value.values()), "")
    if not value:
        return None
    text = unescape(str(value))
    text = TAG_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def find_doi(item: Dict[str, Any]) -> Optional[str]:
    for ev in item.get("electronicVersions", []):
        doi = ev.get("doi")
        if doi:
            return doi.strip()
    for ident in item.get("identifiers", []):
        src = (ident.get("idSource") or "").lower()
        val = ident.get("value") or ident.get("id") or ""
        if src == "doi" and val:
            return val.replace("https://doi.org/", "").strip()
    for link in item.get("links", []):
        url = link.get("url", "")
        m = DOI_RE.search(url)
        if m:
            return m.group(0)
    return None


def find_issued(item: Dict[str, Any]) -> Optional[str]:
    statuses = [s for s in item.get("publicationStatuses", []) if s.get("publicationDate")]
    if not statuses:
        return None
    # prefer an explicit "Published" status, else the first one
    published = [s for s in statuses
                 if "published" in ((s.get("publicationStatus") or {}).get("uri", "").lower())]
    s = (published or statuses)[0]
    d = s.get("publicationDate", {})
    year = d.get("year")
    if not year:
        return None
    if d.get("month") and d.get("day"):
        return f"{year}-{int(d['month']):02d}-{int(d['day']):02d}"
    if d.get("month"):
        return f"{year}-{int(d['month']):02d}"
    return str(year)


def current_staff_orgs(staff: List[Dict[str, Any]], orgs: Dict[str, Dict[str, Any]],
                       today: Optional[str] = None) -> List[str]:
    """Org uuids from a person's staff associations, best first.

    Active today (primary first, newest start first); otherwise the most recently ended
    one. Associations that start in the future are ignored.
    """
    today = today or time.strftime("%Y-%m-%d")
    known = [a for a in staff if a["org"] in orgs and (a.get("start") or "") <= today]
    active = [a for a in known if not a.get("end") or a["end"] >= today]
    if active:
        active.sort(key=lambda a: (not a["primary"], _neg(a.get("start"))))
    else:
        active = sorted(known, key=lambda a: _neg(a.get("end")))[:1]
    out: List[str] = []
    for a in active:
        if a["org"] not in out:
            out.append(a["org"])
    return out


def _neg(date: Optional[str]) -> List[int]:
    # sort key that orders ISO dates newest first
    return [-ord(c) for c in (date or "")]


def build_author(contrib: Dict[str, Any], persons: Dict[str, Dict[str, Any]],
                 orgs: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    person = contrib.get("person") or contrib.get("externalPerson") or {}
    uuid = person.get("uuid")
    info = persons.get(uuid, {})

    name = info.get("name")
    if not name:
        n = contrib.get("name") or {}
        name = " ".join(x for x in (n.get("firstName", ""), n.get("lastName", "")) if x).strip()

    author: Dict[str, Any] = {"name": name or "Unknown"}
    if uuid:
        author["uuid"] = uuid
    orcid = info.get("orcid")
    if orcid:
        author["orcid"] = orcid.strip().strip("/")

    # The MCP loader stores ONE faculty per author uuid (affiliation[0], first record wins),
    # so it must not depend on which paper is read first. Use the person's own staff
    # profile; fall back to the organisations listed on this contribution.
    org_uuids = current_staff_orgs(info.get("staff") or [], orgs)
    if not org_uuids:
        org_uuids = [o.get("uuid") for o in contrib.get("organizations", [])]
    affiliations = []
    for ou in org_uuids:
        o = orgs.get(ou)
        if o:
            affiliations.append({
                "name": o["name"],
                "faculty_name": o["faculty_name"],
                "type": o["type"],
                "uuid": o["uuid"],
            })
    if affiliations:
        author["affiliation"] = affiliations
    return author


def is_author(contrib: Dict[str, Any]) -> bool:
    role = ((contrib.get("role") or {}).get("uri", "")).lower()
    if not role:
        return True
    return "author" in role or "contributor" in role


def transform(item: Dict[str, Any], persons: Dict[str, Dict[str, Any]],
             orgs: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    title = clean_text((item.get("title") or {}).get("value"))
    if not title:
        return None

    record: Dict[str, Any] = {"id": item.get("uuid") or str(item.get("pureId"))}
    record["title"] = title
    record["abstract"] = clean_text(item.get("abstract")) or clean_text(item.get("bibliographicalNote"))

    authors = [build_author(c, persons, orgs) for c in item.get("contributors", [])
              if is_author(c)]
    if not authors:
        authors = [{"name": "Unknown"}]
    record["author"] = authors

    issued = find_issued(item)
    if issued:
        record["issued"] = issued
    language = iso_language(item.get("language") or {})
    if language:
        record["language"] = language
    ptype = normalise_type(item.get("type") or {})
    if ptype:
        record["type"] = ptype
    doi = find_doi(item)
    if doi:
        record["doi"] = doi
    return record
