#!/usr/bin/env python3
"""Checks this Raspberry Pi's running Docker containers for updates and installs them safely.

For each compose project (stack) with an update: test it as it is now, pull the new image, stop it,
back it up, test the backup, update, test again, and roll back if anything fails.
Alerts can go to a Gotify server. Uses only the Python standard library.

  docker_updater.py check                    list what is available; changes and sends nothing
  docker_updater.py verify [--project P]     run the online tests only
  docker_updater.py run [--project P] [--force] [--retry]
  docker_updater.py recover                  undo an update that was cut short (runs at boot)
  docker_updater.py test-alert
"""
import argparse, fcntl, hashlib, http.client, json, os, pwd, re, shutil, socket, sqlite3, ssl
import stat, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ETC = Path(os.environ.get("DU_ETC", "/etc/docker-updater"))
VAR = Path(os.environ.get("DU_VAR", "/var/lib/docker-updater"))
BACKUPS = Path(os.environ.get("DU_BACKUPS", "/var/backups/docker-updater"))
UA = "Mozilla/5.0 (compatible; docker-updater/1.0)"
# Testing aid: "backup" fails the backup test, "update" fails the tests after an update.
SIMULATE = os.environ.get("DU_SIMULATE_FAILURE", "")
LABEL = "com.docker.compose."
# No new update starts after this long, so a run ends well before systemd's two-hour limit.
MAX_START_MINUTES = 45
DEFAULTS = {"alert_only": [], "ignore": [], "update_last": [], "addresses": {}, "test_all_addresses_after": [],
            "gotify_url": "", "system_docker": True, "rootless_users": [], "keep_backups": 3, "max_data_gb": 10}


class Failure(Exception):
    """A step failed; the message is safe to put in an alert."""


def log(msg):
    print(msg, flush=True)


def env_of(config):
    return dict(e.split("=", 1) for e in config.get("Env") or [] if "=" in e)


def shared_dir(path):
    """A folder rootless Docker can pass through but not list (the umask would otherwise block it)."""
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o711)
    return path


def run(cmd, timeout=600, check=True, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    if check and r.returncode:
        raise Failure(f"`{' '.join(cmd[-4:])[:120]}` failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return r


# ---------------------------------------------------------------- settings, state, alerts

def load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def save(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def load_config(path):
    try:
        given = json.loads(Path(path).read_text())
    except FileNotFoundError:
        raise Failure(f"{path} is missing")
    except ValueError as e:
        raise Failure(f"{path} is not valid JSON: {e}")
    if not isinstance(given, dict):
        raise Failure(f"{path} must start with {{ and end with }}")
    unknown = sorted(given.keys() - DEFAULTS.keys())
    if unknown:
        raise Failure(f"{path} has unknown settings: {', '.join(unknown)}")
    wrong = [k for k, v in given.items() if type(v) is not type(DEFAULTS[k])]
    wrong += [f"addresses for {k}" for k, v in given.get("addresses", {}).items() if type(v) is not list] if "addresses" not in wrong else []
    wrong += [k for k in ("keep_backups", "max_data_gb") if k not in wrong and given.get(k, 1) < 1]
    if wrong:
        raise Failure(f"{path} has a wrong kind of value for: {', '.join(wrong)}")
    return {**DEFAULTS, **given}


class Alerts:
    """Alerts are always written to the log, and also sent to Gotify if it is set up."""

    def __init__(self, cfg):
        self.url, self.host, self.token = cfg["gotify_url"].rstrip("/"), socket.gethostname(), ""
        if self.url:
            try:
                self.token = (ETC / "gotify.token").read_text().strip()
            except FileNotFoundError:
                raise Failure(f"gotify_url is set, but {ETC / 'gotify.token'} is missing")
        self.spool = VAR / "unsent-alerts.json"

    def _post(self, msg):
        req = urllib.request.Request(self.url + "/message", json.dumps(msg).encode(),
                                     {"Content-Type": "application/json", "X-Gotify-Key": self.token})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)["id"]

    def send(self, title, body, priority=5):
        log(f"ALERT [{title}]\n{body}")
        if not self.url:
            return
        queue = load(self.spool, []) + [{"title": f"{self.host}: {title}", "message": body, "priority": priority}]
        self.flush(queue)

    def flush(self, queue=None, attempts=6):
        """Unsent alerts are kept and retried, because Gotify itself may be the thing being updated."""
        if not self.url:
            return True
        queue = load(self.spool, []) if queue is None else queue
        while queue:
            for n in range(attempts):
                try:
                    log(f"alert delivered to Gotify, message id {self._post(queue[0])}")
                    queue.pop(0)
                    break
                except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
                    log(f"alert not delivered ({e}); attempt {n + 1} of {attempts}")
                    if n + 1 < attempts:
                        time.sleep(5)
            else:
                break
        save(self.spool, queue)
        return not queue


# ---------------------------------------------------------------- registry

ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.docker.distribution.manifest.v2+json"])


def parse_ref(ref):
    """-> (registry, repository, tag, pinned digest)"""
    ref, _, digest = ref.partition("@")
    first, slash, rest = ref.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = "docker.io", ref
    repo, _, tag = path.partition(":")
    if registry in ("docker.io", "index.docker.io"):
        registry = "registry-1.docker.io"
        if "/" not in repo:
            repo = "library/" + repo
    return registry, repo, tag or "latest", digest


class Registry:
    def __init__(self):
        self.tokens, self.cache = {}, {}

    def _open(self, registry, repo, path, method="GET"):
        url = path if path.startswith("https://") else f"https://{registry}/v2/{repo}/{path}"
        for attempt in range(4):
            headers = {"Accept": ACCEPT, "User-Agent": UA}
            if (registry, repo) in self.tokens:
                headers["Authorization"] = "Bearer " + self.tokens[registry, repo]
            try:
                return urllib.request.urlopen(urllib.request.Request(url, headers=headers, method=method), timeout=30)
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    self._login(registry, repo, e.headers.get("WWW-Authenticate", ""))
                elif e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(3 * (attempt + 1))
                else:
                    raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == 3:
                    raise
                time.sleep(3 * (attempt + 1))
        raise Failure(f"no answer from {registry}")

    def _login(self, registry, repo, challenge):
        a = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        if not a.get("realm", "").startswith("https://"):
            raise Failure(f"{registry} asked for an unknown kind of sign-in")
        q = urllib.parse.urlencode({"service": a.get("service", ""), "scope": f"repository:{repo}:pull"})
        req = urllib.request.Request(a["realm"] + "?" + q, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.load(r)
        self.tokens[registry, repo] = d.get("token") or d["access_token"]

    def digest(self, registry, repo, tag):
        with self._open(registry, repo, f"manifests/{tag}", "HEAD") as r:
            return r.headers["Docker-Content-Digest"]

    def image(self, registry, repo, tag):
        """What the tag points to now, for this Pi's processor type."""
        key = registry, repo, tag
        if key not in self.cache:
            with self._open(registry, repo, f"manifests/{tag}") as r:
                raw = r.read()
            top = "sha256:" + hashlib.sha256(raw).hexdigest()
            m, ids = json.loads(raw), {top}
            if "manifests" in m:
                mine = [x for x in m["manifests"] if x.get("platform", {}).get("architecture") == "arm64"
                        and x["platform"].get("os") == "linux"]
                if not mine:
                    raise Failure(f"{repo}:{tag} has no ARM64 version")
                ids.add(mine[0]["digest"])
                with self._open(registry, repo, "manifests/" + mine[0]["digest"]) as r:
                    m = json.load(r)
            ids.add(m["config"]["digest"])
            with self._open(registry, repo, "blobs/" + m["config"]["digest"]) as r:
                conf = json.load(r)
            self.cache[key] = {"digest": top, "ids": ids, "config": conf.get("config") or {},
                               "created": conf.get("created", ""), "size": sum(x["size"] for x in m["layers"])}
        return self.cache[key]

    def tags(self, registry, repo):
        key = registry, repo, "\0tags"
        if key not in self.cache:
            out, path = [], "tags/list?n=1000"
            for _ in range(40):
                with self._open(registry, repo, path) as r:
                    out += json.load(r).get("tags") or []
                    nxt = re.search(r'<([^>]+)>;\s*rel="?next', r.headers.get("Link", ""))
                if not nxt:
                    break
                path = urllib.parse.urljoin(f"https://{registry}/", nxt[1])
                if urllib.parse.urlsplit(path).hostname != registry:
                    raise Failure(f"{registry} returned an unexpected link")
            self.cache[key] = out
        return self.cache[key]


def shape(tag):
    """'2-1.4-alpine' -> ('#-#.#-alpine', (2, 1, 4))"""
    return re.sub(r"\d+", "#", tag), tuple(int(n) for n in re.findall(r"\d+", tag))


def newer_tag(tag, tags):
    """The newest tag written in the same style as this one, if it is newer."""
    pattern, now = shape(tag)
    if not now:
        return None
    best = now, None
    for t in tags:
        p, v = shape(t)
        # A jump of over 1000 is a date or build number, not a version.
        if p == pattern and v > best[0] and all(abs(a - b) < 1000 for a, b in zip(v, now)):
            best = v, t
    return best[1]


def is_exact(tag, digest):
    return bool(digest) or bool(re.match(r"v?\d+\.\d+\.\d+", tag))


SEMVER = re.compile(r"v?\d+(\.\d+){1,3}$")


def describe(reg, where, image, versions):
    """A readable version for an image: its label, its environment, a matching tag, or its build date."""
    registry, repo, _ = where
    if image["digest"] in versions:
        return versions[image["digest"]]
    labels, env = image["config"].get("Labels") or {}, env_of(image["config"])
    found = labels.get("org.opencontainers.image.version", "")
    # Images built on Ubuntu inherit Ubuntu's own version label.
    if labels.get("org.opencontainers.image.ref.name") in ("ubuntu", "debian") or not SEMVER.match(found):
        found = ""
    name = repo.rsplit("/", 1)[-1].upper().replace("-", "_")
    found = found or env.get({"POSTGRES": "PG_VERSION"}.get(name, name + "_VERSION"), "")
    if not found:
        try:
            candidates = sorted((t for t in reg.tags(registry, repo) if SEMVER.match(t)),
                                key=lambda t: (shape(t)[1], len(t)), reverse=True)
            for t in candidates[:25]:
                if reg.digest(registry, repo, t) in image["ids"]:
                    found = t
                    break
        except (OSError, Failure, ValueError, KeyError) as e:
            log(f"could not look up a version name for {repo}: {e}")
    if found:
        versions[image["digest"]] = found
    return found or f"build {image['created'][:10] or 'unknown'} ({image['digest'][7:15]})"


# ---------------------------------------------------------------- docker

class Daemon:
    """The Pi's normal Docker ("system"), or the rootless Docker of one user."""

    def __init__(self, name):
        self.name, self.user = name, "root" if name == "system" else name
        try:
            pw = pwd.getpwnam(self.user)
        except KeyError:
            raise Failure(f"rootless_users names {name}, but this Pi has no such user")
        address = "/run/docker.sock" if name == "system" else f"/run/user/{pw.pw_uid}/docker.sock"
        self.env = ["env", "-i", "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "HOME=" + pw.pw_dir, "USER=" + self.user,
                    "DOCKER_HOST=unix://" + address, f"XDG_RUNTIME_DIR=/run/user/{pw.pw_uid}"]

    def docker(self, *args, **kw):
        return run(["runuser", "-u", self.user, "--", *self.env, "docker", *args], cwd="/", **kw)

    def inspect(self, ids):
        return json.loads(self.docker("inspect", *ids).stdout) if ids else []

    def containers(self):
        return self.inspect(self.docker("ps", "-q").stdout.split())

    def image(self, ref):
        r = self.docker("image", "inspect", ref, check=False)
        return json.loads(r.stdout)[0] if r.returncode == 0 else None


class Project:
    def __init__(self, daemon, name, containers):
        self.daemon, self.name = daemon, name
        self.key = f"{daemon.name}-{name}"
        self.load_containers(containers)
        labels = [c["Config"]["Labels"] for c in containers]
        self.dir = labels[0].get(LABEL + "project.working_dir", "")
        self.files = labels[0].get(LABEL + "project.config_files", "").split(",")
        # Started at different times, some containers may not record the env file.
        self.env_files = sorted({e for l in labels for e in l.get(LABEL + "project.environment_file", "").split(",") if e})

    def load_containers(self, containers):
        self.containers = {c["Config"]["Labels"][LABEL + "service"]: c for c in containers}

    def refresh(self):
        cs = self.daemon.inspect(self.daemon.docker(
            "ps", "-aq", "--filter", f"label={LABEL}project={self.name}", "--filter", f"label={LABEL}oneoff=False").stdout.split())
        keep = set(self.containers)
        self.load_containers([c for c in cs if c["Config"]["Labels"][LABEL + "service"] in keep])
        missing = keep - set(self.containers)
        if missing:
            raise Failure(f"container missing for {', '.join(sorted(missing))}")

    def compose(self, *args, **kw):
        cmd = ["compose", "-p", self.name, "--project-directory", self.dir]
        for f in self.files:
            cmd += ["-f", f]
        for f in self.env_files:
            cmd += ["--env-file", f]
        return self.daemon.docker(*cmd, *args, **kw)

    def config(self):
        return json.loads(self.compose("config", "--format", "json").stdout)

    def drift(self):
        """Services whose compose file changed since they were started. Updating would apply those edits too."""
        now = dict(l.split() for l in self.compose("config", "--hash", "*").stdout.splitlines() if len(l.split()) == 2)
        return [s for s, c in self.containers.items() if now.get(s) != c["Config"]["Labels"][LABEL + "config-hash"]]

    def up(self, recreate=False):
        # Never remove containers first: "up" carries unnamed volumes over from the existing container.
        self.compose("up", "-d", "--no-deps", "--no-build", "--pull", "never",
                     *(["--force-recreate"] if recreate else []), *self.containers)


def is_postgres(c):
    return bool(re.search(r"postg(res|is)", parse_ref(c["Config"]["Image"])[1]))


def is_mariadb(c):
    return bool(re.search(r"mariadb|mysql", parse_ref(c["Config"]["Image"])[1]))


# ---------------------------------------------------------------- online tests

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


def fetch(url, context):
    """-> (HTTP status or None, headers, error text)"""
    opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=15) as r:
            r.read(65536)
            return r.status, r.headers, ""
    except urllib.error.HTTPError as e:
        return e.code, e.headers, ""
    except (OSError, http.client.HTTPException) as e:
        return None, {}, str(getattr(e, "reason", e))


def port_open(host, port):
    """Docker accepts connections even when the app behind the port is dead, then drops them. So check that it holds."""
    try:
        with socket.create_connection((host, port), timeout=5) as s:
            s.settimeout(1)
            try:
                return s.recv(1) != b""
            except TimeoutError:
                return True  # connected, and waiting for us to speak first
    except OSError:
        return False


class Tester:
    def __init__(self, cfg):
        self.addresses = cfg["addresses"]
        self.trusted = ssl.create_default_context()
        if (ETC / "ca.pem").exists():
            self.trusted.load_verify_locations(ETC / "ca.pem")
        self.unchecked = ssl._create_unverified_context()

    @staticmethod
    def ports(project):
        """-> [(IP address, port)] that the stack publishes on this Pi"""
        found = set()
        for c in project.containers.values():
            for p, bindings in (c["HostConfig"]["PortBindings"] or {}).items():
                for b in bindings or []:
                    if p.endswith("/tcp") and b["HostPort"]:
                        ip = b.get("HostIp", "")
                        found.add(({"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(ip, ip), int(b["HostPort"])))
        return sorted(found)

    def targets(self, project):
        """-> [(kind, name, where)]"""
        return [("port", str(port), (ip, port)) for ip, port in self.ports(project)] \
            + [("address", url, url) for url in self.addresses.get(project.name, [])]

    def probe(self, kind, where):
        if kind == "port":
            ip, port = where
            if not port_open(ip, port):
                return "closed"
            for scheme in ("http", "https"):
                code, _, _ = fetch(f"{scheme}://{f'[{ip}]' if ':' in ip else ip}:{port}/", self.unchecked)
                if code and not (scheme == "http" and code == 400):
                    return code
            return "open"
        code, _, err = fetch(where, self.trusted)
        return f"no answer ({err[:80]})" if code is None else code

    @staticmethod
    def good(result):
        return result == "open" or isinstance(result, int) and result < 500

    @classmethod
    def same(cls, before, after):
        if isinstance(before, int) and isinstance(after, int) and before < 400 and after < 400:
            return True
        return before == after

    def online(self, project):
        """One pass over the containers themselves. -> list of problems"""
        project.refresh()
        bad = []
        for s, c in project.containers.items():
            st = c["State"]
            health = (st.get("Health") or {}).get("Status", "none")
            if not st["Running"] or st["Restarting"]:
                bad.append(f"{s} is {st['Status']}")
            elif health not in ("healthy", "none"):
                bad.append(f"{s} health is {health}")
            elif is_postgres(c):
                bad += self.postgres(project, s, c)
        return bad

    @staticmethod
    def postgres(project, service, c):
        env = env_of(c["Config"])
        user = env.get("POSTGRES_USER", "postgres")
        # A changed sorting library can silently break indexes, so treat a mismatch as a failure.
        q = ("select count(*) from pg_database where datallowconn and datcollversion is not null and "
             "datcollversion is distinct from pg_database_collation_actual_version(oid)")
        major = int((re.match(r"\d+", env.get("PG_MAJOR", "0")) or ["0"])[0])
        r = project.daemon.docker("exec", c["Id"], "psql", "-U", user, "-d", env.get("POSTGRES_DB", user), "-Atc",
                                  q if major >= 15 else "select 0", check=False, timeout=60)
        if r.returncode:
            return [f"{service} does not answer queries"]
        return [f"{service} text sorting version changed"] if r.stdout.strip() != "0" else []

    def baseline(self, project, everything=False):
        bad, results = self.online(project), {}
        for kind, name, where in self.targets(project):
            result = self.probe(kind, where)
            results[f"{kind} {name}"] = kind, where, result
            if not self.good(result):
                bad.append(f"{kind} {name}: {result}")
        if everything:
            for url in (u for urls in self.addresses.values() for u in urls):
                if f"address {url}" not in results:
                    results[f"address {url}"] = "address", url, self.probe("address", url)
        return results, bad

    def wait_until_good(self, project, baseline, images, timeout=420, settle=30):
        """Everything must match the earlier results, and still do so after a pause. -> list of problems"""
        end, good_since, bad = time.time() + timeout, None, ["not tested"]
        restarts = None
        while time.time() < end:
            try:
                bad = self.online(project)
                for s, c in project.containers.items():
                    if s in images and c["Image"] != images[s]:
                        bad.append(f"{s} is not running the expected image")
                if not bad:
                    for name, (kind, where, before) in baseline.items():
                        after = self.probe(kind, where)
                        if not self.same(before, after):
                            bad.append(f"{name}: {after} (was {before})")
            except Failure as e:
                bad = [str(e)]
            count = sum(c["RestartCount"] for c in project.containers.values())
            if not bad and count == restarts and good_since and time.time() - good_since >= settle:
                return []
            if bad:
                good_since = None
            elif good_since is None or count != restarts:
                good_since = self.back_at = time.time()
            restarts = count
            time.sleep(5)
        return bad or ["the containers keep restarting"]


# ---------------------------------------------------------------- backup and restore

def data_paths(project):
    """The project's own data: [(host path, writable)]. Sockets and system paths are left out."""
    found = {}
    for c in project.containers.values():
        for m in c["Mounts"]:
            src = os.path.realpath(m.get("Source") or "/")
            if m["Type"] not in ("bind", "volume") or not os.path.exists(src):
                continue
            volume = "/docker/volumes/" in src
            system = src == "/" or re.match(r"/(etc|run|proc|sys|dev|usr|var/run|var/lib)(/|$)", src)
            mode = os.stat(src).st_mode
            if (system and not volume) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                continue
            found[src] = found.get(src, False) or m["RW"]
    # A folder inside another one is covered by the outer one, which then counts as writable too.
    return [(p, any(rw for q, rw in found.items() if (q + "/").startswith(p + "/"))) for p in sorted(found)
            if not any(p != q and p.startswith(q + "/") for q in found)]


def mount_points():
    lines = Path("/proc/self/mountinfo").read_text().splitlines()
    return [re.sub(r"\\(\d{3})", lambda m: chr(int(m[1], 8)), l.split()[4]) for l in lines]


def data_problem(project, others):
    """Why this stack's data could not be put back safely after a failed update, or None.

    Putting data back replaces whole folders, so each one must belong to this stack alone."""
    for c in project.containers.values():
        for m in c["Mounts"]:
            src = os.path.realpath(m.get("Source") or "/")
            if m["Type"] != "bind" or not m["RW"] or not (os.path.isdir(src) or os.path.isfile(src)):
                continue
            if src == "/":
                return "it can write to this Pi's whole disk"
            # Clock and name files such as /etc/localtime are often shared this way, and only read.
            if re.match(r"/(boot|etc|usr|var/lib)(/|$)", src) and "/docker/volumes/" not in src \
                    and not (os.path.isfile(src) and re.match(r"/etc/[^/]+$|/usr/share/zoneinfo/", src)):
                return f"it can write to the system folder {src}"
    homes, mounts = {os.path.realpath(u.pw_dir) for u in pwd.getpwall()}, mount_points()
    for path, writable in data_paths(project):
        if not writable:
            continue
        if path.count("/") < 2 or path in homes:
            return f"it uses all of {path}, not a folder of its own"
        if any((m + "/").startswith(path + "/") for m in mounts):
            return f"{path} is, or contains, a separate drive or network share"
        for c in others:
            if any((os.path.realpath(m["Source"]) + "/").startswith(path + "/") for m in c["Mounts"] if m.get("Source")):
                return f"{path} is also used by the container {c['Name'].lstrip('/')}"
    return None


def fingerprint(root):
    """Every file's path, type, owner, permissions and contents."""
    out, root = {}, Path(root)
    for p in [root, *(root.rglob("*") if root.is_dir() else [])]:
        st = p.lstat()
        extra = ""
        if stat.S_ISREG(st.st_mode):
            with open(p, "rb") as f:
                extra = hashlib.file_digest(f, "sha256").hexdigest()
        elif stat.S_ISLNK(st.st_mode):
            extra = os.readlink(p)
        elif stat.S_ISSOCK(st.st_mode):
            continue  # tar does not store sockets; the app recreates them
        out[str(p.relative_to(root))] = (st.st_mode, st.st_uid, st.st_gid, extra)
    return out


def tar_create(archive, path):
    run(["tar", "--zstd", "--numeric-owner", "--acls", "--xattrs", "-cpf", str(archive),
         "-C", os.path.dirname(path), "--", os.path.basename(path)], timeout=3600)


def tar_extract(archive, dest):
    run(["tar", "--zstd", "--numeric-owner", "--acls", "--xattrs", "-xpf", str(archive), "-C", str(dest)], timeout=3600)


def is_sqlite(path):
    with open(path, "rb") as f:
        return f.read(16) == b"SQLite format 3\0"


def size_of(path):
    return int(run(["du", "-sb", path]).stdout.split()[0])


class Backup:
    def __init__(self, folder):
        self.dir = Path(folder)
        self.info = load(self.dir / "manifest.json", {})

    @classmethod
    def create(cls, project, old_images):
        folder = BACKUPS / project.key / time.strftime("%Y%m%d-%H%M%S")
        folder.mkdir(parents=True, mode=0o700)
        self = cls(folder)
        self.info = {"project": project.name, "daemon": project.daemon.name, "dir": project.dir, "files": project.files,
                     "env_files": project.env_files, "services": sorted(project.containers), "images": old_images,
                     "data": [], "complete": False}
        for n, (path, writable) in enumerate(data_paths(project)):
            tar_create(folder / f"data-{n}.tar.zst", path)
            self.info["data"].append({"archive": f"data-{n}.tar.zst", "path": path, "writable": writable})
        settings = {f for f in map(str, Path(project.dir).iterdir()) if os.path.isfile(f)}
        settings |= set(project.files) | set(project.env_files)
        run(["tar", "--zstd", "-cpPf", str(folder / "settings.tar.zst"), "--", *sorted(settings)])
        save(folder / "manifest.json", self.info)
        return self

    def test(self, project):
        """Restore the backup to a scratch folder, compare every file, and open the databases it holds."""
        if SIMULATE == "backup":
            raise Failure("backup test failed (simulated failure)")
        scratch = VAR / "restore-test"
        shutil.rmtree(scratch, ignore_errors=True)
        shared_dir(scratch)
        summary = {"files": 0, "databases": 0}
        try:
            run(["tar", "--zstd", "-tf", str(self.dir / "settings.tar.zst")])
            restored = {}
            for n, d in enumerate(self.info["data"]):
                tar_extract(self.dir / d["archive"], shared_dir(scratch / str(n)))
                copy = scratch / str(n) / os.path.basename(d["path"])
                want, got = fingerprint(d["path"]), fingerprint(copy)
                if want != got:
                    differ = sorted(k for k in want.keys() | got.keys() if want.get(k) != got.get(k))
                    raise Failure(f"backup of {d['path']} does not match the original ({len(differ)} differences)")
                summary["files"] += len(got)
                restored[d["path"]] = copy
            for s, c in project.containers.items():
                if is_postgres(c) or is_mariadb(c):
                    self.test_server(project, s, c, restored)
                    summary["databases"] += 1
            for copy in restored.values():
                for f in [copy] if copy.is_file() else copy.rglob("*"):
                    if f.is_file() and not f.is_symlink() and is_sqlite(f):
                        db = sqlite3.connect(f)
                        ok = db.execute("PRAGMA integrity_check").fetchone()[0]
                        db.close()
                        if ok != "ok":
                            raise Failure(f"restored database {f.name} is damaged: {ok[:80]}")
                        summary["databases"] += 1
        except sqlite3.Error as e:
            raise Failure(f"a restored database could not be opened: {e}")
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        self.info["complete"] = True
        save(self.dir / "manifest.json", self.info)
        return summary

    @staticmethod
    def test_server(project, service, c, restored):
        """Start the database's current image on the restored copy, with no network, and dump everything."""
        name, docker = f"docker-updater-restore-test-{service}", project.daemon.docker
        args = ["run", "-d", "--name", name, "--network", "none"]
        for m in c["Mounts"]:
            src = os.path.realpath(m.get("Source") or "/")
            for path, copy in restored.items():
                if src == path or src.startswith(path + "/"):
                    args += ["-v", f"{copy}{src[len(path):]}:{m['Destination']}"]
        env = env_of(c["Config"])
        if is_postgres(c):
            args += ["-e", "PGDATA=" + env["PGDATA"]] if "PGDATA" in env else []
            args += ["-e", "POSTGRES_PASSWORD=unused", c["Image"]]
            dump = f"pg_dumpall -U '{env.get('POSTGRES_USER', 'postgres')}' >/dev/null"
        else:
            args += [c["Image"], "--skip-grant-tables"]
            dump = "$(command -v mariadb-dump || command -v mysqldump) --all-databases >/dev/null"
        docker("rm", "-f", name, check=False)
        try:
            docker(*args)
            for _ in range(30):
                time.sleep(2)
                r = docker("exec", name, "sh", "-c", dump, check=False, timeout=900)
                if r.returncode == 0:
                    logs = docker("logs", name)
                    if "init process complete" in logs.stdout + logs.stderr:
                        raise Failure(f"the restored {service} database was empty")
                    return
            raise Failure(f"the restored {service} database could not be read: {r.stderr.strip()[-200:]}")
        finally:
            docker("rm", "-f", "-v", name, check=False)

    def restore_data(self):
        """Put the backed-up data back in place. The replaced data is set aside until the restore is complete."""
        for d in self.info["data"]:
            if not d["writable"]:
                continue
            path = Path(d["path"])
            staging, aside = path.with_name(path.name + ".du-restore"), path.with_name(path.name + ".du-replaced")
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(mode=0o700)
            tar_extract(self.dir / d["archive"], staging)
            if aside.exists():  # left by an earlier interrupted restore
                shutil.rmtree(aside) if aside.is_dir() else aside.unlink()
            if path.exists():
                path.rename(aside)
            (staging / path.name).rename(path)
            staging.rmdir()

    def clear_replaced(self):
        for d in self.info["data"]:
            aside = Path(d["path"] + ".du-replaced")
            if aside.exists():
                shutil.rmtree(aside) if aside.is_dir() else aside.unlink()


def prune_backups(key, keep):
    """Keep the newest tested backups; drop older ones and any that never passed their test."""
    folders = sorted(p for p in (BACKUPS / key).glob("*") if p.is_dir())
    tested = [p for p in folders if load(p / "manifest.json", {}).get("complete")]
    for p in folders:
        if p not in tested[-keep:]:
            shutil.rmtree(p)


# ---------------------------------------------------------------- the update itself

class Updater:
    def __init__(self):
        self.cfg, self.state = load_config(ETC / "config.json"), load(VAR / "state.json", {})
        self.alerts, self.reg, self.tester = Alerts(self.cfg), Registry(), Tester(self.cfg)
        names = ["system"] * self.cfg["system_docker"] + self.cfg["rootless_users"]
        self.daemons = {n: Daemon(n) for n in names}
        for k in ("versions", "notified", "failed"):
            self.state.setdefault(k, {})

    def save(self):
        save(VAR / "state.json", self.state)

    def once(self, key, value):
        """True the first time this value is seen, so each new version is announced once."""
        if self.state["notified"].get(key) == value:
            return False
        self.state["notified"][key] = value
        self.save()
        return True

    def discover(self, only=None):
        """-> (projects, containers not managed by compose)"""
        projects, loose = [], []
        for d in self.daemons.values():
            groups = {}
            for c in d.containers():
                labels = c["Config"]["Labels"] or {}
                if labels.get(LABEL + "oneoff") == "True":
                    continue
                if LABEL + "project" in labels:
                    groups.setdefault(labels[LABEL + "project"], []).append(c)
                else:
                    loose.append((d, c))
            projects += [Project(d, n, cs) for n, cs in groups.items()]
        last = self.cfg["update_last"]
        projects.sort(key=lambda p: (p.name in last, p.name))
        if only:
            chosen = [p for p in projects if p.name == only]
            if not chosen:
                raise Failure(f"no running stack is called {only}. Running now: {', '.join(p.name for p in projects) or 'none'}")
            return chosen, []
        return projects, loose

    def look_up(self, daemon, c):
        """-> dict describing the container's update situation"""
        ref = c["Config"]["Image"]
        registry, repo, tag, pin = parse_ref(ref)
        local = {c["Image"], (c.get("ImageManifestDescriptor") or {}).get("digest")}
        img = daemon.image(c["Image"]) or {}
        local |= {d.split("@")[1] for d in img.get("RepoDigests") or []}
        out = {"name": c["Name"].lstrip("/"), "ref": ref, "update": False, "newer_tag": None}
        if not pin:
            new = self.reg.image(registry, repo, tag)
            if not new["ids"] & local:
                old = {"digest": next((d.split("@")[1] for d in img.get("RepoDigests") or []), c["Image"]),
                       "ids": local, "config": c["Config"], "created": img.get("Created", "")}
                out.update(update=True, digest=new["digest"], size=new["size"],
                           old=describe(self.reg, (registry, repo, tag), old, self.state["versions"]),
                           new=describe(self.reg, (registry, repo, tag), new, self.state["versions"]))
                if out["old"] == out["new"]:
                    out["old"] += f" ({old['created'][:10]})"
                    out["new"] += f" (rebuilt {new['created'][:10]})"
        out["newer_tag"] = newer_tag(tag, self.reg.tags(registry, repo)) if shape(tag)[1] else None
        out["exact"], out["tag"] = is_exact(tag, pin), tag
        return out

    def scan(self, only=None):
        """-> ([(project, {service: info})] to update, [info] to announce only, [problem])"""
        tell, problems, jobs, groups = [], [], [], []
        projects, loose = self.discover(only)
        ignore = self.cfg["ignore"]
        for p in projects:
            if p.name in ignore:
                log(f"{p.name}: ignored")
                continue
            if not all(map(os.path.isfile, p.files)):
                jobs += [(p.daemon, c, "its compose file is not on this Pi, so it cannot be updated automatically", {}, None)
                         for c in p.containers.values()]
                continue
            hands_off = "you update this yourself" if p.name in self.cfg["alert_only"] else None
            try:
                services = p.config()["services"]
                built = {v.get("image") for v in services.values() if "build" in v}  # may be shared by services without "build"
            except (Failure, ValueError) as e:
                problems.append(f"{p.name}: compose file could not be read: {e}")
                continue
            updates = {}
            for s, c in p.containers.items():
                if c["Config"]["Image"] in built or "build" in services.get(s, {}):
                    log(f"{c['Name'].lstrip('/')}: built on this Pi, nothing to check")
                    continue
                jobs.append((p.daemon, c, hands_off, updates, s))
            groups.append((p, updates))
        for d, c in loose:
            if c["Name"].startswith("/docker-updater-") or c["Name"].lstrip("/") in ignore:
                continue
            jobs.append((d, c, "not managed by a compose file", {}, None))
        with ThreadPoolExecutor(6) as pool:
            for job, found in zip(jobs, pool.map(self.try_look_up, jobs)):
                self._sort(job, found, tell, problems)
        self.save()
        return [(p, updates) for p, updates in groups if updates], tell, problems

    def try_look_up(self, job):
        try:
            return self.look_up(job[0], job[1])
        except (OSError, Failure, ValueError, KeyError) as e:
            return e

    def _sort(self, job, i, tell, problems):
        _, c, hands_off, updates, service = job
        name = c["Name"].lstrip("/")
        if isinstance(i, Exception):
            problems.append(f"{name}: could not check {c['Config']['Image']}: {i}")
            return
        log(f"{name}: " + (f"update {i['old']} -> {i['new']}" if i["update"] else "current")
            + (f"; newer tag {i['newer_tag']} (now on {i['tag']})" if i["newer_tag"] else ""))
        if i["update"] and not hands_off and not i["exact"]:
            updates[service] = i
        elif i["update"]:
            why = hands_off or "pinned to an exact version"
            tell.append((f"{name}/build", i["digest"], f"{name}: {i['old']} → {i['new']} ({why})"))
        if i["newer_tag"]:
            why = hands_off or ("pinned to an exact version" if i["exact"] else "larger version change")
            tell.append((f"{name}/tag", i["newer_tag"], f"{name}: {i['tag']} → {i['newer_tag']} ({why})"))

    def run(self, only=None, force=False, retry=False):
        started = time.time()
        self.alerts.flush()
        if self.state.get("in_progress"):
            self.recover()
        todo, tell, problems = self.scan(only)
        news = [text for key, value, text in tell if self.once(key, value)]
        if news:
            self.alerts.send("Updates available (not automatic)", "These need you to update them:\n" + "\n".join("• " + n for n in news), 4)
        if problems and self.once("check-problems", sorted(problems)):
            self.alerts.send("Update check failed", "\n".join("• " + p for p in problems), 8)
        if not problems:
            self.state["notified"].pop("check-problems", None)
        if force and only and not todo:
            todo = [(p, {}) for p in self.discover(only)[0] if p.name not in self.cfg["alert_only"] + self.cfg["ignore"]]
        ok = not problems
        for project, updates in todo:
            wanted = {s: u["digest"] for s, u in updates.items()}
            if not retry and wanted and self.state["failed"].get(project.key) == wanted:
                log(f"{project.name}: this version failed before, waiting for a newer one (use --retry to try again)")
                continue
            if time.time() - started > MAX_START_MINUTES * 60:
                log(f"{project.name}: out of time for today, will update tomorrow")
                continue
            ok &= self.update(project, updates)
        self.alerts.flush()
        self.save()
        log("finished" + ("" if ok else " with failures"))
        return ok

    def blockers(self, project):
        """Reasons to leave this stack alone, checked before anything is touched."""
        gone = [s for s, c in project.containers.items() if not project.daemon.image(c["Image"])]
        if gone:
            yield (f"the image {', '.join(gone)} is running on was deleted from this Pi, so a rollback would be "
                   "impossible. Update it once yourself, then automatic updates resume")
        changed = project.drift()
        if changed:
            yield (f"the compose file was edited after {', '.join(changed)} started, so updating would apply those "
                   "edits too. Start it once yourself with the current file, then updates resume")
        others = [c for d in self.daemons.values() for c in d.containers()
                  if d is not project.daemon or (c["Config"]["Labels"] or {}).get(LABEL + "project") != project.name]
        problem = data_problem(project, others)
        if problem:
            yield f"{problem}, so its data could not be put back safely. Add it to alert_only and update it yourself"
        elif sum(size_of(p) for p, _ in data_paths(project)) > self.cfg["max_data_gb"] * 2**30:
            yield (f"its data is over the max_data_gb limit of {self.cfg['max_data_gb']} GB, and it would be offline while "
                   "all of that is backed up. Raise the limit, or add it to alert_only and update it yourself")

    @staticmethod
    def retry_hint(project):
        return f"It will wait for a newer version. To try this one again: sudo docker-updater run --project {project.name} --retry"

    @staticmethod
    def images_of(project):
        return {s: {"id": c["Image"], "ref": c["Config"]["Image"],
                    "keep": f"docker-updater-previous/{project.name}-{s}:latest".lower()}
                for s, c in project.containers.items()}

    @staticmethod
    def point_tags(daemon, old, ids):
        for s, o in old.items():
            if "@" not in o["ref"]:
                daemon.docker("tag", ids[s], o["ref"] if ":" in o["ref"].rsplit("/", 1)[-1] else o["ref"] + ":latest")

    def update(self, project, updates):
        title = project.name
        versions = "\n".join(f"• {u['name']}: {u['old']} → {u['new']}" for u in updates.values()) \
            or "• no new version (full test run)"
        wanted = {s: u["digest"] for s, u in updates.items()}
        if self.once(f"{project.key}/update", wanted):
            self.alerts.send(f"Update available: {title}" if updates else f"Test run: {title}",
                             versions + "\nBacking up and updating now.", 4)
        begun, step, backup, touched = time.time(), "Checking the stack", None, False
        d = project.daemon
        old = self.images_of(project)
        try:
            for reason in self.blockers(project):
                raise Failure(reason)
            step = "Testing before the update"
            everything = project.name in self.cfg["test_all_addresses_after"]
            baseline, bad = self.tester.baseline(project, everything)
            if bad:
                raise Failure("it was already failing: " + "; ".join(bad))
            step = "Checking free space"
            need = sum(size_of(p) for p, _ in data_paths(project)) * 3 + sum(u["size"] * 3 for u in updates.values())
            for where in {str(BACKUPS), str(VAR), d.docker("info", "-f", "{{.DockerRootDir}}").stdout.strip()}:
                if shutil.disk_usage(where).free < need + 2 * 2**30:
                    raise Failure(f"not enough free space on {where}: needs {need / 2**30 + 2:.1f} GB")
            step = "Downloading the new version"
            older = {}
            new_ids = {s: o["id"] for s, o in old.items()}
            for s, u in updates.items():
                repo = re.sub(r":[^:/]+$", "", u["ref"])
                d.docker("pull", "-q", f"{repo}@{u['digest']}", timeout=1800)
                new_ids[s] = d.image(f"{repo}@{u['digest']}")["Id"]
                u["pulled"] = f"{repo}@{u['digest']}"
            for s, o in old.items():
                older[s] = (d.image(o["keep"]) or {}).get("Id")
                d.docker("tag", o["id"], o["keep"])

            step = "Backing up"
            self.state["in_progress"] = {"project": project.name, "daemon": d.name, "title": title, "backup": None,
                                         "wanted": wanted, "baseline": baseline, "services": sorted(old)}
            self.save()
            touched = True
            down = time.time()
            project.compose("stop", "-t", "60")
            backup = Backup.create(project, old)
            step = "Testing the backup"
            summary = backup.test(project)
            size = size_of(str(backup.dir)) / 2**20
            log(f"{project.name}: backup tested: {summary}, {size:.1f} MB in {backup.dir}")
            self.state["in_progress"]["backup"] = str(backup.dir)
            self.save()

            step = "Updating"
            self.point_tags(d, old, new_ids)
            project.up(recreate=not updates)
            step = "Testing after the update"
            bad = ["simulated failure"] if SIMULATE == "update" else self.tester.wait_until_good(project, baseline, new_ids)
            if bad:
                raise Failure("; ".join(bad))
        except Exception as e:  # whatever went wrong, the old version must come back
            why = str(e) if isinstance(e, Failure) else f"{type(e).__name__}: {e}"
            log(f"{project.name}: FAILED at '{step}': {why}")
            self.keep_logs(project)
            if touched:
                result = self.roll_back(project, old, backup if step in ("Updating", "Testing after the update") else None, baseline)
            else:
                result = "Nothing was changed; the current version is still running."
            if step in ("Updating", "Testing after the update") and wanted:
                self.state["failed"][project.key] = wanted  # do not take it down for the same version every day
                result += "\n" + self.retry_hint(project)
            self.state.pop("in_progress", None)
            self.save()
            prune_backups(project.key, self.cfg["keep_backups"])
            for u in updates.values():
                if "pulled" in u:
                    d.docker("image", "rm", u["pulled"], check=False)
            if self.once(f"{project.key}/failure", [wanted, step, why]) or touched:
                self.alerts.send(f"Update FAILED: {title}", f"{versions}\nFailed step: {step}\nDetails: {why}\n{result}", 8)
            return False

        self.state.pop("in_progress", None)
        self.state["failed"].pop(project.key, None)
        self.state["notified"].pop(f"{project.key}/failure", None)
        self.save()
        prune_backups(project.key, self.cfg["keep_backups"])
        for s, i in older.items():
            if i and i not in (old[s]["id"], new_ids[s]):
                d.docker("image", "rm", i, check=False)  # refuses if anything still uses it
        tests = [n for n in baseline if not n.startswith("port ")] if not everything else ["all addresses"]
        self.alerts.send(f"Update complete: {title}" if updates else f"Test run complete: {title}", "\n".join([
            versions,
            f"Backup: {size:.1f} MB, restore tested ({summary['files']} files, {summary['databases']} databases)",
            f"Tests passed: {len(project.containers)} container(s) running" + "".join(f", {t}" for t in tests),
            f"Took {(time.time() - begun) / 60:.1f} min, offline for {(self.tester.back_at - down) / 60:.1f} min"]), 4)
        return True

    def keep_logs(self, project):
        """Container logs can hold private data, so they stay on this Pi and out of the alert."""
        folder = VAR / "failure-logs"
        folder.mkdir(mode=0o700, exist_ok=True)
        r = project.compose("logs", "--no-color", "--tail", "200", check=False)
        f = folder / f"{project.key}.log"
        f.touch(mode=0o600)
        f.write_text(r.stdout + r.stderr)
        log(f"container logs saved to {f}")

    def roll_back(self, project, old, backup, baseline):
        """-> a sentence for the alert"""
        d = project.daemon
        try:
            log(f"{project.name}: rolling back")
            self.point_tags(d, old, {s: o["id"] for s, o in old.items()})
            if backup:
                project.compose("stop", "-t", "60")
                backup.restore_data()
            project.up()
            bad = self.tester.wait_until_good(project, baseline, {s: o["id"] for s, o in old.items()})
            if bad:
                raise Failure("; ".join(bad))
            if backup:
                backup.clear_replaced()
                return "Rolled back: the previous version and its data are restored, and all tests pass."
            return "The previous version is running again, and all tests pass."
        except Exception as e:
            where = f" Backup: {backup.dir}" if backup else ""
            return f"ROLLBACK ALSO FAILED, this needs you now: {e}.{where}"

    def recover(self):
        """Finish an update that was cut short, for example by a power cut, by going back to the old version."""
        p = self.state.get("in_progress")
        if not p:
            log("nothing to recover")
            return True
        d = self.daemons[p["daemon"]]
        for _ in range(60):  # Docker may still be starting
            if d.docker("info", check=False).returncode == 0:
                break
            time.sleep(5)
        ids = d.docker("ps", "-aq", "--filter", f"label={LABEL}project={p['project']}", "--filter", f"label={LABEL}oneoff=False").stdout.split()
        cs = [c for c in d.inspect(ids) if c["Config"]["Labels"][LABEL + "service"] in p["services"]]
        backup = Backup(p["backup"]) if p["backup"] else None
        project = Project(d, p["project"], cs)
        # Without a tested backup the update had not begun, so the containers still have their old images.
        result = self.roll_back(project, backup.info["images"] if backup else self.images_of(project), backup, p["baseline"])
        self.state["failed"][project.key] = p["wanted"]
        self.state.pop("in_progress", None)
        self.save()
        self.alerts.send(f"Update FAILED: {p['title']}", f"The update was interrupted before it finished.\n{result}\n{self.retry_hint(project)}", 8)
        return "ALSO FAILED" not in result


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("command", choices=["check", "verify", "run", "recover", "test-alert"])
    a.add_argument("--project", help="only this compose project")
    a.add_argument("--force", action="store_true", help="with --project: do the whole procedure even if it is current")
    a.add_argument("--retry", action="store_true", help="try a version again that failed before")
    a = a.parse_args()
    if os.geteuid():
        sys.exit("run this with sudo")
    os.umask(0o077)
    shared_dir(VAR)
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    u = Updater()
    if a.command == "test-alert":
        if not u.alerts.url:
            sys.exit(f"Alerts are not set up: gotify_url in {ETC / 'config.json'} is empty")
        u.alerts.send("Test alert", "Docker Container Updater alerts from this Pi are working.", 5)
        sys.exit(0 if not load(u.alerts.spool, []) else 1)
    if a.command == "verify":
        ok = True
        for p in u.discover(a.project)[0]:
            try:
                results, bad = u.tester.baseline(p)
            except Failure as e:
                results, bad = {}, [str(e)]
            log(f"{'FAIL' if bad else 'ok  '} {p.name}: {'; '.join(bad) or ', '.join(f'{n}={r[2]}' for n, r in results.items()) or 'running'}")
            ok &= not bad
        sys.exit(not ok)
    lock = open(VAR / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another run is in progress")
    if a.command == "check":
        todo, tell, problems = u.scan(a.project)
        for p in u.discover(a.project)[0]:
            if p.name not in u.cfg["ignore"] + u.cfg["alert_only"] and all(map(os.path.isfile, p.files)):
                try:
                    problems += [f"{p.name} will not be updated: {reason}" for reason in u.blockers(p)]
                except Failure as e:
                    problems.append(f"{p.name}: {e}")
        log("\nTo update: " + (", ".join(p.name for p, _ in todo) or "nothing"))
        log("Alert only:\n" + ("\n".join("  " + t for _, _, t in tell) or "  nothing"))
        log("Problems:\n" + ("\n".join("  " + p for p in problems) or "  none"))
        sys.exit(bool(problems))
    if a.command == "recover":
        sys.exit(not u.recover())
    sys.exit(not u.run(a.project, a.force, a.retry))


if __name__ == "__main__":
    try:
        main()
    except Failure as e:
        sys.exit(f"Error: {e}")
