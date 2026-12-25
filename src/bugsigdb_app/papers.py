"""A paper's citation, from Europe PMC, written the way BugSigDB writes it."""

import re

import httpx

URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


class Unavailable(Exception):
    """Europe PMC did not answer, so nothing is known about the paper."""


def identify(text: str) -> dict[str, str] | None:
    """{"pmid": ...} or {"doi": ...} from what a person pastes: an ID or a link to PubMed or doi.org."""
    if doi := re.search(r"\b10\.\d{4,9}/[^\s?#]+", text):
        return {"doi": doi[0].rstrip(".,;")}
    if pmid := re.fullmatch(r"(?:PMID:?\s*|https?://pubmed\.ncbi\.nlm\.nih\.gov/)?0*([1-9]\d{0,8})/?", text.strip(), re.IGNORECASE):
        return {"pmid": pmid[1]}
    return None


async def lookup(paper: dict[str, str]) -> dict[str, str | None] | None:
    """The study fields (as in `records`) of a paper given as {"pmid": ...} or {"doi": ...}; None if there is no such paper."""
    query = f'EXT_ID:{paper["pmid"]} AND SRC:MED' if "pmid" in paper else 'DOI:"{}"'.format(paper["doi"].replace('"', ""))
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(URL, params={"query": query, "format": "json", "resultType": "core"})
            r.raise_for_status()
            found = r.json()["resultList"]["result"]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        raise Unavailable from e
    return citation(min(found, key=lambda x: "pmid" not in x)) if found else None  # a preprint's DOI can have several


def citation(found: dict) -> dict[str, str | None]:
    def author(a: dict) -> str:
        initials = "".join(f"{c}." for c in a.get("initials", ""))
        return f"{a['lastName']} {initials}".strip() if a.get("lastName") else a.get("collectiveName", "")

    names = [author(a) for a in found.get("authorList", {}).get("author", [])]
    return {
        "pmid": found.get("pmid"), "doi": found.get("doi"), "title": found.get("title", "").removesuffix(".") or None,
        "authors": ", ".join(n for n in names if n) or None,
        "journal": found.get("journalInfo", {}).get("journal", {}).get("title"), "year": found.get("pubYear"),
        "keywords": ", ".join(sorted(found.get("keywordList", {}).get("keyword", []))) or None,
    }
