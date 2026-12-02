#!/usr/bin/env python3
"""Backup Make.com (scenarios, data stores, connections) to local dir + git.

Docs: https://developers.make.com/api-documentation/api-reference
Auth: Authorization: Token <MAKE_API_TOKEN>, base e.g. https://us2.make.com/api/v2

Usage:
  python3 make_backup.py                 # full backup (reads .env next to script)
  python3 make_backup.py --discover      # list organizations/teams, no backup
  python3 make_backup.py --check         # check token/ping, no backup

Env (or .env file next to script):
  MAKE_API_TOKEN      required
  MAKE_BASE_URL       default https://us2.make.com/api/v2
  MAKE_TEAM_ID        optional, comma-separated (e.g. "123,456"). If empty -> all teams.
  MAKE_ORGANIZATION_ID optional, comma-separated. Used to limit team discovery.
  BACKUP_DIR          default <script_dir>/backups
  RETENTION_DAYS      default 30 (0 = keep all snapshots)
  GIT_PUSH            default auto (true if inside git repo). Set 1/0 to force.
  GIT_REMOTE/BRANCH   default origin / current branch
  PAGE_LIMIT          default 100
  REQUEST_TIMEOUT     default 30
  MAX_RETRIES         default 3
  DATASTORE_MAX_RECORDS default 0 (0 = all records)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import urllib.error


DEFAULT_BASE_URL = "https://us2.make.com/api/v2"
SNAPSHOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")


def log(msg: str) -> None:
    print(msg, flush=True)


def load_dotenv(path: str) -> None:
    """Minimal .env loader (no dependency). Does not override real env."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                    v = v[1:-1]
                if k and k not in os.environ:
                    os.environ[k] = v
    except FileNotFoundError:
        pass


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_int(name: str, default: int) -> int:
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    v = env(name, "")
    if v == "":
        return default
    return v.lower() in ("1", "true", "yes", "y", "on")


def slugify(name: str, maxlen: int = 60) -> str:
    s = re.sub(r"[^\w.-]+", "_", name or "unnamed", flags=re.UNICODE)
    s = s.strip("._") or "unnamed"
    return s[:maxlen]


class ApiError(Exception):
    def __init__(self, status: int | None, url: str, body: str):
        super().__init__(f"HTTP {status} {url}: {body[:300]}")
        self.status = status
        self.url = url
        self.body = body


class MakeClient:
    def __init__(self, base_url: str, token: str, timeout: int = 30, max_retries: int = 3):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.max_retries = max_retries

    def _request(self, method: str, path: str, params: dict | None = None) -> object:
        url = self.base + path
        if params:
            # doseq=True to support cols[] style lists
            flat: dict = {}
            for k, v in params.items():
                if v is None:
                    continue
                flat[k] = v
            url += "?" + urllib.parse.urlencode(flat, doseq=True)
        headers = {
            "Authorization": f"Token {self.token}",
            "Accept": "application/json",
            "User-Agent": "make-backup/1.0",
        }
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            req = urllib.request.Request(url, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    raw = resp.read().decode("utf-8", errors="replace")
                    if "application/json" in ctype or raw.lstrip().startswith(("{", "[")):
                        return json.loads(raw) if raw.strip() else {}
                    return raw
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace") if hasattr(e, "read") else ""
                status = getattr(e, "code", None)
                if status in (429,) or (status and 500 <= status < 600):
                    last_err = ApiError(status, url, body)
                    time.sleep(min(2 ** attempt, 30))
                    continue
                raise ApiError(status, url, body) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last_err = e  # type: ignore[assignment]
                time.sleep(min(2 ** attempt, 30))
        assert last_err is not None
        raise last_err

    def get(self, path: str, params: dict | None = None) -> object:
        return self._request("GET", path, params)

    def get_all(self, path: str, params: dict, list_key: str, limit: int) -> list:
        """Offset pagination via pg[offset]/pg[limit]. Returns concatenated list_key items."""
        out: list = []
        offset = 0
        while True:
            p = dict(params)
            p["pg[limit]"] = limit
            p["pg[offset]"] = offset
            data = self.get(path, p)
            assert isinstance(data, dict), f"unexpected response for {path}"
            items = data.get(list_key, [])
            out.extend(items or [])
            if not items or len(items) < limit:
                break
            offset += limit
        return out


def safe_get(client: MakeClient, path: str, params: dict | None = None):
    """GET that returns (ok, data_or_error). 403/404 are non-fatal by design."""
    try:
        return True, client.get(path, params)
    except ApiError as e:
        return False, f"HTTP {e.status}: {e.body[:200]}"
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:200]


def resolve_teams(client: MakeClient, team_ids: list[str], org_ids: list[str], limit: int):
    """Return list of {'id': int, 'name': str, 'organizationId': int|None}."""
    teams: list[dict] = []
    if team_ids:
        for tid in team_ids:
            ok, data = safe_get(client, f"/teams/{tid}")
            if ok and isinstance(data, dict) and isinstance(data.get("team"), dict):
                t = data["team"]
                teams.append({"id": t["id"], "name": t.get("name", tid), "organizationId": t.get("organizationId")})
            else:
                log(f"WARN: team {tid} not readable: {data}; using id only")
                teams.append({"id": int(tid), "name": f"team_{tid}", "organizationId": None})
        return teams

    ok, orgs_data = safe_get(client, "/organizations")
    orgs: list[dict] = []
    if ok and isinstance(orgs_data, dict) and isinstance(orgs_data.get("organizations"), list):
        orgs = orgs_data["organizations"]
    if org_ids:
        wanted = {int(x) for x in org_ids}
        orgs = [o for o in orgs if o.get("id") in wanted]
    if not orgs and not ok:
        raise SystemExit(f"ERROR: cannot list organizations: {orgs_data}. Set MAKE_TEAM_ID explicitly.")

    for org in orgs:
        oid = org["id"]
        if org_ids and str(oid) not in org_ids and oid not in [int(x) for x in org_ids]:
            continue
        # 1) teams embedded in /organizations response
        embedded = org.get("teams") or []
        # 2) full list via /teams?organizationId=
        listed: list = []
        ok_t, teams_data = safe_get(client, "/teams", {"organizationId": oid, "pg[limit]": 500})
        if ok_t and isinstance(teams_data, dict) and isinstance(teams_data.get("teams"), list):
            listed = teams_data["teams"]
        merged: dict[int, dict] = {}
        for t in embedded:
            if isinstance(t, dict) and "id" in t:
                merged[int(t["id"])] = {"id": int(t["id"]), "name": t.get("name", str(t["id"])), "organizationId": oid}
        for t in listed:
            if isinstance(t, dict) and "id" in t:
                merged[int(t["id"])] = {"id": int(t["id"]), "name": t.get("name", str(t["id"])), "organizationId": oid}
        if not merged:
            log(f"WARN: no teams found for organization {oid} ({org.get('name')}). Check token scopes (teams:read).")
        teams.extend(merged.values())
    return teams


def backup_team(client: MakeClient, team: dict, team_dir: str, limit: int, max_records: int) -> dict:
    tid = team["id"]
    os.makedirs(f"{team_dir}/scenarios", exist_ok=True)
    os.makedirs(f"{team_dir}/data-stores", exist_ok=True)
    os.makedirs(f"{team_dir}/connections", exist_ok=True)
    stats = {"scenarios": 0, "blueprints": 0, "data_stores": 0, "records": 0, "connections": 0, "errors": 0}

    with open(f"{team_dir}/team.json", "w", encoding="utf-8") as f:
        json.dump(team, f, ensure_ascii=False, indent=2)

    # ---- scenarios ----
    try:
        scenarios = client.get_all("/scenarios", {"teamId": tid}, "scenarios", limit)
    except ApiError as e:
        log(f"WARN: team {tid}: cannot list scenarios: {e}")
        scenarios = []
        stats["errors"] += 1
    for sc in scenarios:
        sid = sc.get("id")
        sname = slugify(str(sc.get("name", sid)))
        detail: object = sc
        ok, d = safe_get(client, f"/scenarios/{sid}")
        if ok:
            detail = d.get("scenario", d) if isinstance(d, dict) else d
        ok_bp, bp = safe_get(client, f"/scenarios/{sid}/blueprint")
        blueprint = bp.get("response", bp) if ok_bp and isinstance(bp, dict) else None
        ok_draft, bp_draft = safe_get(client, f"/scenarios/{sid}/blueprint", {"draft": "true"})
        blueprint_draft = bp_draft.get("response", bp_draft) if ok_draft and isinstance(bp_draft, dict) else None
        ok_v, versions = safe_get(client, f"/scenarios/{sid}/blueprints")
        payload = {
            "scenario": detail,
            "blueprint": blueprint.get("blueprint", blueprint) if isinstance(blueprint, dict) else blueprint,
            "blueprint_draft": blueprint_draft.get("blueprint", blueprint_draft) if isinstance(blueprint_draft, dict) else blueprint_draft,
            "blueprint_versions": versions,
            "backed_up_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        with open(f"{team_dir}/scenarios/{sid}_{sname}.json", "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        stats["scenarios"] += 1
        if blueprint:
            stats["blueprints"] += 1
        if not (ok and ok_bp):
            stats["errors"] += 1

    # ---- data stores ----
    try:
        stores = client.get_all("/data-stores", {"teamId": tid}, "dataStores", limit)
    except ApiError as e:
        log(f"WARN: team {tid}: cannot list data-stores: {e} (need datastores:read)")
        stores = []
        stats["errors"] += 1
    for st in stores:
        dsid = st.get("id")
        dsname = slugify(str(st.get("name", dsid)))
        ok, details = safe_get(client, f"/data-stores/{dsid}")
        meta = details.get("dataStore", details) if ok and isinstance(details, dict) else st
        records: list = []
        offset = 0
        while True:
            if max_records and len(records) >= max_records:
                records = records[:max_records]
                break
            ok_r, page = safe_get(client, f"/data-stores/{dsid}/data", {"pg[limit]": limit, "pg[offset]": offset})
            if not ok_r or not isinstance(page, dict):
                stats["errors"] += 1
                break
            batch = page.get("records", []) or []
            records.extend(batch)
            if len(batch) < limit:
                break
            offset += limit
        with open(f"{team_dir}/data-stores/{dsid}_{dsname}.json", "w", encoding="utf-8") as f:
            json.dump({"dataStore": meta, "records": records, "records_count": len(records)}, f, ensure_ascii=False, indent=2)
        stats["data_stores"] += 1
        stats["records"] += len(records)

    # ---- connections (metadata only, secrets are NOT exposed by API) ----
    try:
        conns = client.get_all("/connections", {"teamId": tid}, "connections", limit)
    except ApiError as e:
        log(f"WARN: team {tid}: cannot list connections: {e} (need connections:read)")
        conns = []
        stats["errors"] += 1
    for c in conns:
        cid = c.get("id")
        cname = slugify(str(c.get("name", c.get("accountName", cid))))
        ok, details = safe_get(client, f"/connections/{cid}")
        payload = details.get("connection", details) if ok and isinstance(details, dict) else c
        with open(f"{team_dir}/connections/{cid}_{cname}.json", "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        stats["connections"] += 1

    # ---- team variables ----
    ok, variables = safe_get(client, f"/teams/{tid}/variables")
    with open(f"{team_dir}/variables.json", "w", encoding="utf-8") as f:
        json.dump(variables if ok else {"error": variables}, f, ensure_ascii=False, indent=2)

    return stats


def prune_old_snapshots(backup_dir: str, retention_days: int) -> int:
    if retention_days <= 0:
        return 0
    now = dt.datetime.now(dt.timezone.utc)
    removed = 0
    for name in sorted(os.listdir(backup_dir)):
        if not SNAPSHOT_RE.match(name):
            continue
        try:
            snap_dt = dt.datetime.strptime(name, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        if (now - snap_dt).days > retention_days:
            path = os.path.join(backup_dir, name)
            import shutil

            shutil.rmtree(path, ignore_errors=True)
            removed += 1
            log(f"pruned old snapshot {name}")
    return removed


def git_commit_push(repo_dir: str, message: str, remote: str, branch: str) -> bool:
    def run(*args: str) -> tuple[int, str]:
        p = subprocess.run(list(args), cwd=repo_dir, capture_output=True, text=True, timeout=120)
        return p.returncode, (p.stdout + p.stderr).strip()

    code, _ = run("git", "rev-parse", "--is-inside-work-tree")
    if code != 0:
        log("git: not a git repo, skipping commit/push")
        return False
    code_env, _ = run("git", "ls-files", "--error-unmatch", ".env")
    if code_env == 0:
        log("WARNING: .env is tracked by git and may expose MAKE_API_TOKEN! "
            "Run: git rm --cached .env && git commit -m 'stop tracking .env', "
            "then rotate the token at us2.make.com/user/api.")
    run("git", "add", "-A")
    code, status = run("git", "status", "--porcelain")
    if code != 0 or not status:
        log("git: nothing to commit")
        return True
    code, out = run("git", "commit", "-m", message)
    if code != 0:
        log(f"git commit failed: {out}")
        return False
    log(f"git commit: {message}")
    if not branch:
        code, branch = run("git", "branch", "--show-current")
        branch = branch.strip() or "main"
    code, out = run("git", "push", remote, branch)
    if code != 0:
        log(f"git push failed ({remote} {branch}): {out}")
        return False
    log(f"git push ok ({remote} {branch})")
    return True


def main() -> int:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(os.path.join(script_dir, ".env"))
    load_dotenv(os.path.join(os.getcwd(), ".env"))

    ap = argparse.ArgumentParser(description="Backup Make.com to local dir + git")
    ap.add_argument("--discover", action="store_true", help="list organizations/teams, no backup")
    ap.add_argument("--check", action="store_true", help="check token (ping), no backup")
    ap.add_argument("--team-id", default="", help="override MAKE_TEAM_ID (comma-separated)")
    ap.add_argument("--org-id", default="", help="override MAKE_ORGANIZATION_ID")
    ap.add_argument("--backup-dir", default="", help="override BACKUP_DIR")
    ap.add_argument("--no-git-push", action="store_true", help="skip git commit/push")
    args = ap.parse_args()

    base_url = env("MAKE_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    token = env("MAKE_API_TOKEN", "")
    if not token or token.startswith("REPLACE"):
        log("ERROR: MAKE_API_TOKEN is not set. Copy .env.example to .env and fill the token.")
        return 2

    timeout = env_int("REQUEST_TIMEOUT", 30)
    retries = env_int("MAX_RETRIES", 3)
    limit = max(1, min(env_int("PAGE_LIMIT", 100), 1000))
    client = MakeClient(base_url, token, timeout, retries)

    if args.check:
        ok, me = safe_get(client, "/users/me/current-authorization")
        log(f"authorization: {json.dumps(me)[:500] if ok else me}")
        if ok and isinstance(me, dict):
            scope = (me.get("authorization") or {}).get("scope", [])
            log(f"scopes ({len(scope)}): {', '.join(scope)}")
            need = {"scenarios:read", "datastores:read", "connections:read", "teams:read", "organizations:read"}
            missing = sorted(need - set(scope))
            if missing:
                log(f"WARN: token is missing scopes: {', '.join(missing)}")
            else:
                log("scopes: all required scopes present")
        ok_org, orgs = safe_get(client, "/organizations")
        if ok_org and isinstance(orgs, dict):
            log(f"organizations: {[ (o.get('id'), o.get('name')) for o in orgs.get('organizations', []) ]}")
        return 0 if (ok and ok_org) else 1

    team_ids = [t.strip() for t in (args.team_id or env("MAKE_TEAM_ID", "")).split(",") if t.strip()]
    org_ids = [o.strip() for o in (args.org_id or env("MAKE_ORGANIZATION_ID", "")).split(",") if o.strip()]

    teams = resolve_teams(client, team_ids, org_ids, limit)
    log(f"teams resolved: {len(teams)}")
    for t in teams:
        log(f"  - {t['id']} {t.get('name')} (org {t.get('organizationId')})")
    if args.discover:
        return 0

    backup_root = args.backup_dir or env("BACKUP_DIR", "") or os.path.join(script_dir, "backups")
    snap_name = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
    snap_dir = os.path.join(backup_root, snap_name)
    os.makedirs(snap_dir, exist_ok=True)

    total = {"scenarios": 0, "blueprints": 0, "data_stores": 0, "records": 0, "connections": 0, "errors": 0}
    index = {
        "backed_up_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "base_url": base_url,
        "teams": teams,
        "snapshots": snap_name,
        "per_team": {},
    }
    for team in teams:
        team_dir = os.path.join(snap_dir, f"team_{team['id']}_{slugify(str(team.get('name', '')))}")
        os.makedirs(team_dir, exist_ok=True)
        log(f"backup team {team['id']} ({team.get('name')}) ...")
        stats = backup_team(client, team, team_dir, limit, env_int("DATASTORE_MAX_RECORDS", 0))
        for k in total:
            total[k] += stats.get(k, 0)
        index["per_team"][str(team["id"])] = stats
        log(f"  scenarios={stats['scenarios']} blueprints={stats['blueprints']} "
            f"stores={stats['data_stores']} records={stats['records']} conns={stats['connections']}")

    index["total"] = total
    with open(os.path.join(snap_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)

    removed = prune_old_snapshots(backup_root, env_int("RETENTION_DAYS", 30))
    index["pruned"] = removed

    # 'latest' pointer for convenience
    try:
        latest = os.path.join(backup_root, "latest")
        if os.path.islink(latest) or os.path.exists(latest):
            if os.path.islink(latest):
                os.unlink(latest)
        if hasattr(os, "symlink"):
            os.symlink(snap_name, latest)
        else:
            with open(os.path.join(backup_root, "latest.txt"), "w") as f:
                f.write(snap_name)
    except OSError as e:
        log(f"WARN: cannot update latest link: {e}")

    log(f"DONE snapshot={snap_name} total={total}")
    if total["errors"] and total["scenarios"] == 0 and total["data_stores"] == 0:
        log("ERROR: backup is empty, check token scopes (scenarios:read, datastores:read, connections:read, teams:read, organizations:read)")
        return 1

    git_push = (not args.no_git_push) and env_bool("GIT_PUSH", True)
    if git_push:
        # repo is usually the script dir (which is a git checkout on the server)
        ok = git_commit_push(script_dir,
                             f"make backup {snap_name} " + str({k: total[k] for k in ('scenarios', 'data_stores', 'records', 'connections')}),
                             env("GIT_REMOTE", "origin"), env("GIT_BRANCH", ""))
        if not ok:
            log("WARN: git commit/push failed (backup files are still on disk)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
