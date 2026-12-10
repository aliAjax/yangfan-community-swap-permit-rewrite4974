"""Turn neighborhood swap requests into versioned, scope-specific permit references."""
from collections import Counter

from ..errors import ServiceError
from . import catalog, decisions, revisions, signals

ACTION = "resolve-swap-terms"
OBSERVATIONS = {"clause-alert"}
DISPOSITIONS = {"clarified", "sent"}


def candidate(data):
    return catalog.require_features(data, {"district": (1, 99), "category": (1, 20),
                                           "priority": (1, 9), "allow": (0, 1), "limit": (0, 500)})


def validate(data):
    if not isinstance(data, dict) or set(data) != {"keywords", "margin", "depth", "expired_after"}:
        raise ValueError("Provide keywords, margin, maximum results and answer age")
    raw = data["keywords"]
    if not isinstance(raw, dict) or not 1 <= len(raw) <= 60:
        raise ValueError("Keyword buckets must be a nonempty object")
    keywords = {}
    for key, value in raw.items():
        terms = catalog.tokens(key)
        if len(terms) != 1 or terms[0] in keywords:
            raise ValueError("Keywords must be unique single normalized tokens")
        keywords[terms[0]] = revisions.number(value, 1, 20)
    return {"keywords": keywords, "margin": revisions.number(data["margin"], 1, 5),
            "depth": revisions.number(data["depth"], 1, 12),
            "expired_after": revisions.number(data["expired_after"], 1, 86400)}


def route(query, listing, config):
    words = catalog.expand(query, listing.content["aliases"])
    by_intent = Counter(config["keywords"][word] for word in set(words) if word in config["keywords"])
    ordered = sorted(by_intent.items(), key=lambda votes: (-votes[1], votes[0]))
    if not ordered:
        return words, None, "unrecognized"
    best, strength = ordered[0]
    if len(ordered) > 1 and strength-ordered[1][1] < config["margin"]:
        return words, None, "clarify_category"
    return words, best, "interpreted"


def check_signal(db, data):
    event = signals.Observation.parse(data)
    if event.kind != "clause-alert" or event.value not in (0, 1):
        raise ValueError("Clause alert is 0 for cleared or 1 for suspended")
    listing = revisions.load(db, "catalog", event.details["key"])
    if event.subject not in listing.content["candidates"]:
        raise ServiceError(404, "clause_missing", "Alert did not identify a current place rule")
    if revisions.number(event.details["generation"], 1) != listing.generation:
        raise ServiceError(409, "clause_changed", "Alert refers to a superseded permit catalog")


def active_clause(db, row, listing, when):
    alerts = signals.window(db, row["id"], "clause-alert", row["begin"], when)
    recent = next((r for r in alerts if r["details"]["key"] == listing.key
                   and r["details"]["generation"] == listing.generation), None)
    return recent is None or not recent["value"]


def compute(db, listing, current, when, data):
    district = revisions.number(data["district"], 1, 99)
    count = revisions.number(data["tables"], 1, 500)
    words, category, status = route(data["query"], listing, current.content)
    citations = []
    if category is not None:
        for row in catalog.qualified(listing, when, data.get("locale")):
            f = row["facets"]
            if f["district"] == district and f["category"] == category and active_clause(db, row, listing, when):
                citations.append({"id": row["id"], "title": row["title"], "priority": f["priority"],
                                  "allow": bool(f["allow"] and count <= f["limit"]),
                                  "limit": f["limit"], "valid_until": row["end"]})
    citations.sort(key=lambda row: (-row["priority"], row["allow"], row["id"]))
    if citations:
        highest = citations[0]["priority"]
        leading = [row for row in citations if row["priority"] == highest]
        status = "check_conflict" if len({r["allow"] for r in leading}) > 1 else "eligible" if leading[0]["allow"] else "restricted"
    elif category is not None:
        status = "no_current_clause"
    return {"answer": status, "normalized": list(words), "category": category,
            "district": district, "citations": citations[:current.content["depth"]],
            "usable_until": min([when+current.content["expired_after"]] + [r["valid_until"] for r in citations])}


def refresh(db, data):
    issue = decisions.read(db, data["decision"])
    when = revisions.number(data["time"], issue["created"])
    if when >= issue["body"]["usable_until"] or decisions.stale_sources(db, issue):
        raise ServiceError(409, "stale_reference", "Permit receipt must be refreshed")
    listing = revisions.load(db, "catalog", issue["key"])
    for cited in issue["body"]["citations"]:
        row = listing.content["candidates"][cited["id"]]
        if not active_clause(db, row, listing, when):
            raise ServiceError(409, "clause_suspended", "A cited place rule has been suspended")
    return {"answer": issue["body"]["answer"], "citations": issue["body"]["citations"],
            "usable_until": issue["body"]["usable_until"], "decision": issue["decision"]}


def inspect_terms(db, data):
    listing = revisions.load(db, "catalog", data["key"])
    rules = revisions.load(db, "policy", data["key"])
    words, category, reason = route(data["query"], listing, rules.content)
    return {"words": list(words), "category": category, "status": reason,
            "lexicon_generation": listing.generation, "router_generation": rules.generation}


EXTRA_ACTIONS = {"read-current-swap-reference": refresh, "explain-swap-terms": inspect_terms}


def district_rules(db, data):
    listing = revisions.load(db, "catalog", data["key"])
    when = revisions.number(data["time"])
    district = revisions.number(data["district"], 1, 99)
    categories = {}
    withheld = []
    for row in catalog.qualified(listing, when, data.get("locale")):
        f = row["facets"]
        if f["district"] != district:
            continue
        if not active_clause(db, row, listing, when):
            withheld.append(row["id"])
            continue
        item = categories.setdefault(f["category"], {"exceptions": [], "authorizations": []})
        target = "authorizations" if f["allow"] else "exceptions"
        item[target].append({"id": row["id"], "rank": f["priority"], "valid_until": row["end"]})
    for item in categories.values():
        for values in item.values():
            values.sort(key=lambda row: (-row["rank"], row["id"]))
    return {"district": district, "by_category": categories, "suspended": sorted(withheld),
            "catalog_revision": listing.revision}


def query_impact(db, data):
    key = revisions.identifier(data["key"])
    config = revisions.load(db, "policy", key)
    before = revisions.load(db, "catalog", key, data["before"])
    after = revisions.load(db, "catalog", key, data["after"])
    left = route(data["query"], before, config.content)
    right = route(data["query"], after, config.content)
    return {"changed": left != right, "from_tokens": list(left[0]), "to_tokens": list(right[0]),
            "from_category": left[1], "to_category": right[1], "policy_revision": config.revision}


EXTRA_ACTIONS.update({"browse-district-terms": district_rules, "compare-term-rewrites": query_impact})
