"""Radarr and Sonarr API client."""

import copy
import json

import httpx

from .net import local_client


def said(r) -> str:
    """The human message inside a Radarr or Sonarr error body, falling back to the status code."""
    try:
        j = r.json()
    except ValueError:
        j = None
    items = j if isinstance(j, list) else [j] if isinstance(j, dict) else []
    msgs = [str(x.get("errorMessage") or x.get("message")) for x in items if isinstance(x, dict) and (x.get("errorMessage") or x.get("message"))]
    return " ".join(dict.fromkeys(msgs)) or f"HTTP {r.status_code}"


class ArrError(Exception):
    def __init__(self, msg: str = "", status: int | None = None, body: str = ""):
        super().__init__(msg)
        self.status, self.body = status, body


class Arr:
    def __init__(self, app: str, url: str, key: str, transport=None):
        self.app, self.url, self.key, self.transport = app, (url or "").rstrip("/"), key, transport

    @property
    def configured(self) -> bool:
        return bool(self.url and self.key)

    async def req(self, method: str, path: str, timeout: float = 60, **kw):
        if not self.configured:
            raise ArrError(f"{self.app} is not configured")
        try:
            async with local_client(timeout, self.transport) as c:
                r = await c.request(method, f"{self.url}/api/v3{path}", headers={"X-Api-Key": self.key}, **kw)
        except httpx.HTTPError as e:
            raise ArrError(f"{self.app} at {self.url} isn't answering: {type(e).__name__}") from e
        if r.status_code >= 400:
            raise ArrError(f"{self.app.title()} refused the request: {said(r)}", r.status_code, r.text)
        try:
            return r.json() if r.content else None
        except ValueError as e:
            raise ArrError(f"{self.app.title()} at {self.url} answered with something that is not JSON (a login page or proxy?)", r.status_code) from e

    def _want(self, d, kind: type, what: str):
        if not isinstance(d, kind):
            raise ArrError(f"{self.app.title()} at {self.url} sent an unexpected answer for {what}")
        return d

    async def status(self):
        return self._want(await self.req("GET", "/system/status", 15), dict, "system status")

    async def lists(self):
        return self._want(await self.req("GET", "/importlist"), list, "import lists")

    async def schema(self):
        return await self.req("GET", "/importlist/schema")

    async def profiles(self):
        return self._want(await self.req("GET", "/qualityprofile", 20), list, "quality profiles")

    async def clean_level(self) -> str:
        return self._want(await self.req("GET", "/config/importlist", 15), dict, "list settings").get("listSyncLevel", "disabled")

    async def get_list(self, lid: int):
        return await self.req("GET", f"/importlist/{lid}")

    async def put_list(self, body: dict):
        return await self.req("PUT", f"/importlist/{body['id']}", json=body)

    async def post_list(self, body: dict):
        # An empty feed is normal before the first check clears anything; Radarr and Sonarr only warn about it.
        return await self.req("POST", "/importlist?forceSave=true", json=body)

    async def root_folders(self) -> list[str]:
        return [f["path"] for f in await self.req("GET", "/rootfolder", 20) or [] if f.get("path")]

    async def tag_ids(self, labels: list[str]) -> list[int]:
        """Tag labels to ids, creating the ones the app does not know yet."""
        if not labels:
            return []
        have = {t["label"].lower(): t["id"] for t in await self.req("GET", "/tag", 20) or []}
        out = []
        for lab in labels:
            if lab.lower() not in have:
                have[lab.lower()] = (await self.req("POST", "/tag", 20, json={"label": lab.lower()}))["id"]
            out.append(have[lab.lower()])
        return out

    async def test_list(self, body: dict) -> list[str]:
        """The app's own validation. Empty list means the test passed."""
        try:
            await self.req("POST", "/importlist/test", 60, json=body)
        except ArrError as e:
            if e.status != 400:
                raise
            try:
                msgs = [m.get("errorMessage") or str(m) for m in json.loads(e.body)]
            except (ValueError, AttributeError, TypeError):
                msgs = [str(e)]
            return msgs or [str(e)]
        return []

    async def list_action(self, name: str, body: dict, query: dict):
        """startOAuth, getOAuthToken and the like: POST /importlist/action/{name}?query with the list body."""
        return await self.req("POST", f"/importlist/action/{name}", 60, json=body, params=query)

    async def delete_list(self, lid: int):
        return await self.req("DELETE", f"/importlist/{lid}")

    async def lookup(self, term: str) -> list[dict]:
        """Free-text or tmdb:/tvdb:/imdb: lookup in the app's own search."""
        return await self.req("GET", "/movie/lookup" if self.app == "radarr" else "/series/lookup", 60, params={"term": term}) or []

    # Radarr only
    async def list_movies(self):
        return self._want(await self.req("GET", "/importlist/movie", 600, params={"includeRecommendations": "false", "includeTrending": "false", "includePopular": "false"}), list, "list movies")

    async def lookup_movie(self, tmdb_id: int):
        r = await self.req("GET", "/movie/lookup", 60, params={"term": f"tmdb:{tmdb_id}"})
        return r[0] if r else None

    # Sonarr only
    async def lookup_series(self, tvdb_id: int):
        r = await self.req("GET", "/series/lookup", 60, params={"term": f"tvdb:{tvdb_id}"})
        return r[0] if r else None

    # Library removal, both apps. Deletes files and adds an exclusion so no list re-adds it.
    async def library_id(self, ext: int):
        if self.app == "radarr":
            r = await self.req("GET", "/movie", 60, params={"tmdbId": ext})
        else:
            r = await self.req("GET", "/series", 60, params={"tvdbId": ext})
        return r[0]["id"] if r else None

    async def delete_from_library(self, lib_id: int, delete_files: bool, exclude: bool):
        f, x = str(delete_files).lower(), str(exclude).lower()
        if self.app == "radarr":
            return await self.req("DELETE", f"/movie/{lib_id}", 120, params={"deleteFiles": f, "addImportExclusion": x})
        return await self.req("DELETE", f"/series/{lib_id}", 120, params={"deleteFiles": f, "addImportListExclusion": x})

    # Exclusions, both apps, normalised to {id, ext, title, year}
    async def exclusions(self) -> list[dict]:
        out = []
        try:
            if self.app == "radarr":
                page = 1
                while True:
                    d = await self.req("GET", "/exclusions/paged", 60, params={"page": page, "pageSize": 1000, "sortKey": "id", "sortDirection": "descending"})
                    recs = self._want(d, dict, "exclusions").get("records")
                    out += [{"id": r["id"], "ext": r["tmdbId"], "title": r.get("movieTitle", ""), "year": r.get("movieYear", 0)} for r in self._want(recs, list, "exclusions")]
                    if page * 1000 >= d.get("totalRecords", 0) or not recs:
                        break
                    page += 1
            else:
                for r in self._want(await self.req("GET", "/importlistexclusion"), list, "exclusions"):
                    out.append({"id": r["id"], "ext": r["tvdbId"], "title": r.get("title", ""), "year": 0})
        except (KeyError, TypeError) as e:
            raise ArrError(f"{self.app.title()} at {self.url} sent exclusions in an unexpected shape") from e
        return out

    async def add_exclusion(self, ext: int, title: str, year: int):
        if self.app == "radarr":
            return await self.req("POST", "/exclusions", json={"tmdbId": ext, "movieTitle": title, "movieYear": year})
        return await self.req("POST", "/importlistexclusion", json={"tvdbId": ext, "title": title})

    async def remove_exclusion(self, xid: int):
        return await self.req("DELETE", f"/exclusions/{xid}" if self.app == "radarr" else f"/importlistexclusion/{xid}")


def list_url(body: dict) -> str:
    for f in body.get("fields", []):
        if f.get("name") in ("url", "baseUrl"):
            return f.get("value") or ""
    return ""


def list_status(body: dict) -> tuple[str, str]:
    """Derived, never stored. Returns (css class, text)."""
    for f in body.get("fields", []):
        if f.get("name") == "accessToken" and not f.get("value"):
            return "danger", "Trakt sign-in expired"
    auto = body.get("enableAuto", body.get("enableAutomaticAdd", False))
    if body.get("enabled") and auto:
        return "success", "Reading, auto-add on"
    if body.get("enabled"):
        return "info", "Reading"
    return "", "Off"


def auto_key(app: str) -> str:
    return "enableAuto" if app == "radarr" else "enableAutomaticAdd"


def is_custom(app: str, body: dict) -> bool:
    return body.get("implementation") == ("RadarrListImport" if app == "radarr" else "CustomImport")


def make_highbarr_list(app: str, schema: list[dict], orig: dict, feed: str) -> dict:
    """Fill the custom-list schema template from an original list's settings."""
    impl = "RadarrListImport" if app == "radarr" else "CustomImport"
    tpl = copy.deepcopy(next((s for s in schema if s.get("implementation") == impl), None))
    if tpl is None:
        raise ArrError(f"{app} has no {impl} list type")
    for f in tpl.get("fields", []):
        if f["name"] in ("url", "baseUrl"):
            f["value"] = feed
    skip = {"id", "name", "fields", "implementation", "implementationName", "configContract", "infoLink", "listType", "listOrder", "minRefreshInterval", "enabled", "presets"}
    for k, v in orig.items():
        if k in skip or k not in tpl and k not in _carry(app):
            continue
        tpl[k] = copy.deepcopy(v)
    tpl["name"] = "Highbarr: " + orig["name"]
    tpl["enabled"] = True
    tpl[auto_key(app)] = True
    tpl["tags"] = list(orig.get("tags", []))
    tpl.pop("id", None)
    return tpl


def _carry(app: str) -> set:
    if app == "radarr":
        return {"qualityProfileId", "rootFolderPath", "monitor", "minimumAvailability", "tags", "searchOnAdd"}
    return {"qualityProfileId", "rootFolderPath", "shouldMonitor", "monitorNewItems", "seriesType", "seasonFolder", "tags", "searchForMissingEpisodes"}
