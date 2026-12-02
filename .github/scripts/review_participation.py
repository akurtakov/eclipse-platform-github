#!/usr/bin/env python3
"""
Check the review participation of the Eclipse Platform committers in a release
cycle, as proposed in
https://github.com/eclipse-platform/.github/discussions/283, and report the
committers below the minimum in a GitHub issue.

What counts as a review: a submitted GitHub review (approve, request changes or
comment, inline comments included) or a merge of a pull request in one of the
public, non-archived repositories of the organization, authored by someone else
and done inside the release cycle. Plain PR comments and activity on one's own
PRs do not count. A committer counts once per PR.

The committers are those of the Eclipse project in the Eclipse PMI, mapped to
GitHub logins through their Eclipse account profiles.

The release cycle YYYY-MM runs from the GA of the previous simultaneous release
to its own GA, both taken from the SimRel calendar (eclipse-simrel/.github).

Only the Python standard library is needed. Token: $GITHUB_TOKEN or $GH_TOKEN.

Examples:
  review_participation.py --cycle 2026-12 --dry-run
  review_participation.py --cycle 2026-12 --issue-repo akurtakov/eclipse-platform-github
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
SIMREL_DATES = "https://raw.githubusercontent.com/eclipse-simrel/.github/main/wiki/SimRel/{cycle}_dates.json"
PMI_PROJECT = "https://projects.eclipse.org/api/projects/{project}.json"
ECLIPSE_PROFILE = "https://api.eclipse.org/account/profile/{user}"
USER_AGENT = "eclipse-platform-review-participation"
ISSUE_TITLE = "Committers below the review minimum in the {cycle} release cycle"

PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 50, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id number updatedAt author { login } mergedAt mergedBy { login }
        reviews(first: 100) {
          pageInfo { hasNextPage endCursor }
          nodes { author { login } submittedAt state }
        }
      }
    }
  }
}"""

OPENED_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { createdAt author { login } }
    }
  }
}"""

MORE_REVIEWS_QUERY = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on PullRequest {
      reviews(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { author { login } submittedAt state }
      }
    }
  }
}"""


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def parse_time(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_day(value):
    return dt.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)


def http(url, data=None, headers=None, method=None):
    headers = {"User-Agent": USER_AGENT, **(headers or {})}
    body = json.dumps(data).encode() if data is not None else None
    if body is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(6):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429) and (e.headers.get("Retry-After") or e.headers.get("X-RateLimit-Remaining") == "0"):
                reset = int(e.headers.get("X-RateLimit-Reset", time.time() + 60))
                wait = int(e.headers.get("Retry-After") or max(5, reset - time.time() + 2))
                log(f"  rate limited, sleeping {wait}s")
                time.sleep(min(wait, 3700))
                continue
            if e.code >= 500:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"{method or 'GET'} {url}: HTTP {e.code} {e.read().decode('utf-8', 'replace')}") from e
        except (urllib.error.URLError, TimeoutError):
            time.sleep(2 ** attempt)
    raise RuntimeError(f"giving up on {url}")


class GitHub:
    def __init__(self, token):
        self.headers = {"Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"}

    def rest(self, path, params=None, data=None, method=None):
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        return http(url, data, self.headers, method)

    def paginate(self, path, params=None):
        params = dict(params or {}, per_page=100)
        page = 1
        while True:
            items = self.rest(path, dict(params, page=page))
            yield from items
            if len(items) < 100:
                return
            page += 1

    def graphql(self, query, **variables):
        result = http(API + "/graphql", {"query": query, "variables": variables}, self.headers)
        if result.get("errors"):
            raise RuntimeError(f"GraphQL errors: {result['errors']}")
        return result["data"]


# ------------------------------------------------------------------ release cycle

def previous_cycle(cycle):
    year, month = map(int, cycle.split("-"))
    month -= 3
    if month <= 0:
        year, month = year - 1, month + 12
    return f"{year:04d}-{month:02d}"


def ga_date(cycle):
    return parse_day(http(SIMREL_DATES.format(cycle=cycle))["GA"])


def default_cycle(today):
    """The earliest quarterly cycle whose GA is at most 30 days in the past."""
    year = today.year
    for y, m in [(year - 1, 12)] + [(year, m) for m in (3, 6, 9, 12)] + [(year + 1, 3)]:
        cycle = f"{y:04d}-{m:02d}"
        try:
            if ga_date(cycle) + dt.timedelta(days=30) >= today:
                return cycle
        except RuntimeError:
            continue
    sys.exit("Could not determine the release cycle, pass --cycle.")


# ---------------------------------------------------------------- committers

def committers(project):
    """[(eclipse username, full name, lower-case GitHub login or '')]"""
    data = http(PMI_PROJECT.format(project=project))
    if isinstance(data, list):
        data = data[0]
    result = []
    for c in data.get("committers", []):
        user = c.get("username")
        if not user:
            continue
        try:
            profile = http(ECLIPSE_PROFILE.format(user=urllib.parse.quote(user)))
            login = (profile.get("github_handle") or "").strip().lower()
        except RuntimeError as e:
            log(f"  profile lookup failed for {user}: {e}")
            login = ""
        result.append((user, c.get("full_name") or user, login))
    return sorted(result, key=lambda c: c[1].lower())


# ---------------------------------------------------------------- reviews

def list_repos(gh, org):
    return sorted(r["full_name"] for r in gh.paginate(f"/orgs/{org}/repos", {"type": "public"})
                  if not r.get("archived") and not r.get("private"))


def reviews_in_window(gh, repo, since, until):
    """{reviewer login (lower case): set of PR numbers} for one repository."""
    owner, name = repo.split("/")
    reviewed, cursor, prs = {}, None, 0
    while True:
        conn = gh.graphql(PRS_QUERY, owner=owner, name=name, cursor=cursor)["repository"]["pullRequests"]
        for pr in conn["nodes"]:
            if parse_time(pr["updatedAt"]) < since:
                log(f"{repo}: {prs} PRs updated in the window")
                return reviewed
            prs += 1
            author = ((pr["author"] or {}).get("login") or "").lower()
            reviews, page = pr["reviews"]["nodes"], pr["reviews"]["pageInfo"]
            while page["hasNextPage"]:
                more = gh.graphql(MORE_REVIEWS_QUERY, id=pr["id"], cursor=page["endCursor"])["node"]["reviews"]
                reviews += more["nodes"]
                page = more["pageInfo"]
            for review in reviews:
                login = ((review["author"] or {}).get("login") or "").lower()
                if not login or login == author or not review["submittedAt"] or review["state"] == "PENDING":
                    continue
                if since <= parse_time(review["submittedAt"]) < until:
                    reviewed.setdefault(login, set()).add(pr["number"])
            merger = ((pr["mergedBy"] or {}).get("login") or "").lower()
            if merger and merger != author and since <= parse_time(pr["mergedAt"]) < until:
                reviewed.setdefault(merger, set()).add(pr["number"])
        if not conn["pageInfo"]["hasNextPage"]:
            log(f"{repo}: {prs} PRs updated in the window")
            return reviewed
        cursor = conn["pageInfo"]["endCursor"]


def opened_in_window(gh, repo, since, until):
    """{author login (lower case): creation times of the PRs opened in [since, until)}
    for one repository.

    Listed rather than searched: a workflow's GITHUB_TOKEN only searches the
    repositories the workflow has access to."""
    owner, name = repo.split("/")
    opened, cursor = {}, None
    while True:
        conn = gh.graphql(OPENED_QUERY, owner=owner, name=name, cursor=cursor)["repository"]["pullRequests"]
        for pr in conn["nodes"]:
            created = parse_time(pr["createdAt"])
            if created < since:
                return opened
            login = ((pr["author"] or {}).get("login") or "").lower()
            if login and created < until:
                opened.setdefault(login, []).append(created)
        if not conn["pageInfo"]["hasNextPage"]:
            return opened
        cursor = conn["pageInfo"]["endCursor"]


# ---------------------------------------------------------------- report

def format_report(args, since, until, until_effective, repos, below, unmapped, total):
    mention = (lambda login: f"@{login}") if args.mention else (lambda login: f"[{login}](https://github.com/{login})")
    lines = [
        f"Review participation of the `{args.project}` committers in the **{args.cycle}** release cycle, "
        f"as proposed in https://github.com/eclipse-platform/.github/discussions/283.",
        "",
        f"- Release cycle: {since:%Y-%m-%d} ({previous_cycle(args.cycle)} GA) to {until:%Y-%m-%d} ({args.cycle} GA)"
        + (f", measured up to {until_effective:%Y-%m-%d %H:%M} UTC" if until_effective < until else ""),
        f"- Minimum: {args.minimum} reviewed PR(s) authored by someone else",
        f"- What counts: a submitted GitHub review (approve, request changes or comment) or a merge "
        f"of someone else's PR. Plain PR comments and activity on one's own PRs do not count.",
        f"- Opened PRs: PRs the committer opened in the same repositories, in this release cycle "
        f"and in the last year ({until_effective - dt.timedelta(days=365):%Y-%m-%d} to {until_effective:%Y-%m-%d}).",
        f"- Repositories: {', '.join(f'`{r}`' for r in repos)}",
        f"- Committers checked: {total}",
        "",
        f"## Committers below the minimum ({len(below)})",
        "",
    ]
    if below:
        lines.append(f"| Committer | GitHub | Reviewed PRs | Opened PRs ({args.cycle} cycle) | Opened PRs (last year) |")
        lines.append("|---|---|---|---|---|")
        lines += [f"| {full_name} | {mention(login)} | {reviews} | {opened_cycle} | {opened_year} |"
                  for full_name, login, reviews, opened_cycle, opened_year in below]
    else:
        lines.append("None. Thank you all!")
    if unmapped:
        lines += ["", f"## Committers without a GitHub login in their Eclipse profile ({len(unmapped)})", "",
                  "Their reviews cannot be counted; please add your GitHub handle to your Eclipse account.", ""]
        lines += [f"- {full_name} (`{user}`)" for user, full_name in unmapped]
    lines += ["", f"<sub>Generated on {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC.</sub>"]
    return "\n".join(lines) + "\n"


def publish_issue(gh, repo, title, body):
    for issue in gh.paginate(f"/repos/{repo}/issues", {"state": "open"}):
        if issue["title"] == title and "pull_request" not in issue:
            gh.rest(f"/repos/{repo}/issues/{issue['number']}", data={"body": body}, method="PATCH")
            return issue["html_url"], "updated"
    issue = gh.rest(f"/repos/{repo}/issues", data={"title": title, "body": body}, method="POST")
    return issue["html_url"], "created"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cycle", help="release cycle YYYY-MM (default: the current or just finished one)")
    ap.add_argument("--since", help="override the start date YYYY-MM-DD")
    ap.add_argument("--until", help="override the end date YYYY-MM-DD, exclusive")
    ap.add_argument("--org", default="eclipse-platform")
    ap.add_argument("--project", default="eclipse.platform", help="Eclipse PMI project id")
    ap.add_argument("--minimum", type=int, default=1, help="minimum number of reviewed PRs (default 1)")
    ap.add_argument("--issue-repo", help="owner/name to create or update the issue in")
    ap.add_argument("--mention", action="store_true", help="@-mention the committers in the issue")
    ap.add_argument("--dry-run", action="store_true", help="print the report instead of filing an issue")
    args = ap.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        sys.exit("Set GITHUB_TOKEN or GH_TOKEN.")
    gh = GitHub(token)
    now = dt.datetime.now(dt.timezone.utc)

    args.cycle = args.cycle or default_cycle(now)
    since = parse_day(args.since) if args.since else ga_date(previous_cycle(args.cycle))
    until = parse_day(args.until) if args.until else ga_date(args.cycle)
    until_effective = min(until, now)
    log(f"Release cycle {args.cycle}: {since:%Y-%m-%d} .. {until:%Y-%m-%d}")

    people = committers(args.project)
    log(f"{len(people)} committers in {args.project}")

    repos = list_repos(gh, args.org)
    reviewed = {}
    for repo in repos:
        for login, prs in reviews_in_window(gh, repo, since, until_effective).items():
            reviewed.setdefault(login, set()).update((repo, n) for n in prs)

    year_ago = until_effective - dt.timedelta(days=365)
    opened = {}
    for repo in repos:
        for login, created in opened_in_window(gh, repo, min(year_ago, since), until_effective).items():
            opened.setdefault(login, []).extend(created)

    def opened_since(login, start):
        return sum(1 for created in opened.get(login, ()) if created >= start)

    below = [(full_name, login, len(reviewed.get(login, ())), opened_since(login, since), opened_since(login, year_ago))
             for _, full_name, login in people if login and len(reviewed.get(login, ())) < args.minimum]
    unmapped = [(user, full_name) for user, full_name, login in people if not login]
    body = format_report(args, since, until, until_effective, repos, below, unmapped, len(people))
    title = ISSUE_TITLE.format(cycle=args.cycle)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(f"# {title}\n\n{body}")
    if args.dry_run or not args.issue_repo:
        print(f"# {title}\n\n{body}")
        return
    url, action = publish_issue(gh, args.issue_repo, title, body)
    log(f"Issue {action}: {url}")


if __name__ == "__main__":
    main()
