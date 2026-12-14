"""Post due Room Almanac carousels to Instagram and Facebook (runs in GitHub Actions).

Reads social/week-*/schedule.json, posts every item whose time has come and that
social/posted.json doesn't list yet, then records it there. Items more than
MAX_LATE_HOURS late are marked skipped instead of posted, so a paused job never
dumps a backlog all at once.

Needs repository secrets META_TOKEN (a Page access token), META_PAGE_ID and
META_IG_ID. Without them it prints a note and exits cleanly. The token is passed to
curl on stdin, never on the command line.

    python scripts/post_due.py            # post what's due
    python scripts/post_due.py --dry      # show what would be posted
    python scripts/post_due.py --check    # check the token and IDs, post nothing
"""
import datetime, glob, json, os, subprocess, sys, time

GRAPH = "https://graph.facebook.com/" + os.environ.get("META_GRAPH_VERSION", "v27.0")
STATE = "social/posted.json"
MAX_LATE_HOURS = 12
TOKEN = os.environ.get("META_TOKEN", "")
PAGE_ID = os.environ.get("META_PAGE_ID", "")
IG_ID = os.environ.get("META_IG_ID", "")


class GraphError(Exception):
    pass


def q(v):
    return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "") + '"'


def graph(method, path, **params):
    """One Graph API call through curl. All parameters, token included, go in a curl config on stdin."""
    lines = ['silent', 'show-error', 'max-time = 120', f'url = {q(GRAPH + path)}',
             f'data-urlencode = {q("access_token=" + TOKEN)}']
    if method == "GET":
        lines.append("get")
    for k, v in params.items():
        lines.append(f"data-urlencode = {q(f'{k}={v}')}")
    r = subprocess.run(["curl", "-K", "-"], input="\n".join(lines), capture_output=True, text=True)
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise GraphError(f"{path}: no JSON from Meta ({r.stderr.strip() or r.stdout[:200]})")
    if "error" in data:
        e = data["error"]
        raise GraphError(f"{path}: {e.get('message')} (code {e.get('code')}, subcode {e.get('error_subcode')})")
    return data


def wait_ready(container, tries=20):
    for _ in range(tries):
        s = graph("GET", f"/{container}", fields="status_code").get("status_code")
        if s == "FINISHED":
            return
        if s in ("ERROR", "EXPIRED"):
            raise GraphError(f"container {container} is {s}")
        time.sleep(5)
    raise GraphError(f"container {container} not ready after {tries * 5}s")


def post_instagram(item, urls):
    children = []
    for u in urls:
        c = graph("POST", f"/{IG_ID}/media", image_url=u, is_carousel_item="true")["id"]
        wait_ready(c)
        children.append(c)
    if len(children) == 1:
        raise GraphError("Instagram carousels need at least 2 images")
    parent = graph("POST", f"/{IG_ID}/media", media_type="CAROUSEL", children=",".join(children),
                   caption=item["instagram"]["caption"])["id"]
    wait_ready(parent)
    return graph("POST", f"/{IG_ID}/media_publish", creation_id=parent)["id"]


def post_facebook(item, urls):
    ids = [graph("POST", f"/{PAGE_ID}/photos", url=u, published="false")["id"] for u in urls]
    media = {f"attached_media[{i}]": json.dumps({"media_fbid": x}) for i, x in enumerate(ids)}
    post_id = graph("POST", f"/{PAGE_ID}/feed", message=item["facebook"]["message"], **media)["id"]
    try:  # the post is already live: a failed link comment must not make it post twice
        graph("POST", f"/{post_id}/comments", message=item["facebook"]["comment"])
    except GraphError as e:
        print(f"WARNING {item['id']}:facebook posted but the link comment failed: {e}")
    return post_id


def parse(t):
    return datetime.datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def main():
    dry, check = "--dry" in sys.argv, "--check" in sys.argv
    if not (TOKEN and PAGE_ID and IG_ID) and not dry:
        print("Meta secrets not set yet (META_TOKEN, META_PAGE_ID, META_IG_ID). Nothing posted.")
        return 0
    if check:
        page = graph("GET", f"/{PAGE_ID}", fields="name")
        ig = graph("GET", f"/{IG_ID}", fields="username")
        print(f"OK: Facebook Page '{page.get('name')}', Instagram @{ig.get('username')}")
        return 0
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    now = datetime.datetime.now(datetime.timezone.utc)
    failures = 0
    for path in sorted(glob.glob("social/week-*/schedule.json")):
        sched = json.load(open(path, encoding="utf-8"))
        for item in sched["posts"]:
            urls = [sched["media_base"] + "/" + p for p in item["images"]]
            for net, fn in (("instagram", post_instagram), ("facebook", post_facebook)):
                key = f"{item['id']}:{net}"
                when = parse(item[net]["when_utc"])
                if key in state or when > now:
                    continue
                late = (now - when).total_seconds() / 3600
                if late > MAX_LATE_HOURS:
                    print(f"SKIP {key} ({item['slug']}): {late:.0f}h late")
                    if not dry:
                        state[key] = {"skipped": "late", "at": now.isoformat(timespec="seconds")}
                    continue
                if dry:
                    print(f"WOULD POST {key} ({item['slug']}) with {len(urls)} images")
                    continue
                try:
                    pid = fn(item, urls)
                    state[key] = {"id": pid, "at": now.isoformat(timespec="seconds")}
                    print(f"POSTED {key} ({item['slug']}): {pid}")
                except GraphError as e:
                    failures += 1
                    print(f"FAILED {key} ({item['slug']}): {e}")
                json.dump(state, open(STATE, "w"), indent=1)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
