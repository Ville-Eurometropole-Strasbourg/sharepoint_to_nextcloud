#!/usr/bin/env python3
"""Import an archive made by sharepoint_to_zip into Nextcloud over WebDAV."""

import argparse
import base64
import email.utils
import http.client
import json
import os
import posixpath
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

MANIFEST_VERSION = 1
STATE_VERSION = 1
RETRY_DELAYS = (5, 15, 45)
MIB = 1024 * 1024
TIMEOUT = 300
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
COUNTERS = ("files", "versions", "csv", "attachments", "shifted", "no_date")
DATE_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:[.,]\d+)?"
    r"(Z|[+-]\d{2}:?\d{2})?",
    re.IGNORECASE,
)
DEFAULT_FORBIDDEN = {
    "forbidden_filenames": [".htaccess"],
    "forbidden_filename_basenames": ["con", "prn", "aux", "nul"]
    + [f"com{n}" for n in range(10)]
    + [f"lpt{n}" for n in range(10)],
    "forbidden_filename_characters": list('\\/<>:"|?*'),
    "forbidden_filename_extensions": [" ", ".", ".part", ".filepart"],
}
PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop><d:getlastmodified/></d:prop></d:propfind>'
)


class ConfigError(Exception):
    pass


class ArchiveError(Exception):
    pass


class RefusedError(Exception):
    pass


class DavError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


@dataclass
class Config:
    url: str
    user: str
    password: str = field(repr=False)
    dest: list
    ca_bundle: str


@dataclass
class NameRules:
    names: frozenset
    basenames: frozenset
    characters: tuple
    extensions: tuple
    max_chunk: int | None = None
    source: str = "default"


@dataclass
class Upload:
    member: str
    size: int
    mtime: int | None
    label: str
    date: str | None


@dataclass
class Job:
    key: str
    site: str
    kind: str
    group: str
    target: list
    uploads: list
    shifts: list = field(default_factory=list)
    no_date: bool = False


@dataclass
class Archive:
    path: str
    sites: list
    tops: list
    jobs: list
    missing: list
    undescribed: list
    with_versions: bool


def read_env_file(path):
    values = {}
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if not sep or not key.strip():
                raise ConfigError(f"env file: invalid line {number}")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key.strip()] = value
    return values


def check_url(value):
    parts = urllib.parse.urlsplit(value)
    if parts.username is not None or parts.password is not None:
        raise ConfigError("NC_URL must not contain a user name or password")
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and parts.hostname in LOCAL_HOSTS:
        pass
    else:
        raise ConfigError("NC_URL must use https (http only for localhost)")
    if not parts.hostname or parts.query or parts.fragment:
        raise ConfigError("NC_URL is not a valid address")
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path.rstrip("/"), "", "")
    )


def split_dest(value):
    segments = [segment for segment in value.split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        raise ConfigError("the destination must not contain . or ..")
    return segments


def load_config(env_file, env_file_given, environ, dest=None):
    values = {}
    if os.path.isfile(env_file):
        try:
            values = read_env_file(env_file)
        except (OSError, UnicodeDecodeError):
            raise ConfigError("cannot read the env file") from None
    elif env_file_given:
        raise ConfigError("env file not found")

    def get(name):
        return environ[name] if name in environ else values.get(name, "")

    for name in ("NC_URL", "NC_USER", "NC_APP_PASSWORD"):
        if not get(name):
            raise ConfigError(f"{name} is not set")
    ca_bundle = get("NC_CA_BUNDLE")
    if ca_bundle and not os.path.isfile(ca_bundle):
        raise ConfigError("NC_CA_BUNDLE: file not found")
    return Config(
        url=check_url(get("NC_URL")),
        user=get("NC_USER"),
        password=get("NC_APP_PASSWORD"),
        dest=split_dest(dest if dest is not None else get("NC_DEST")),
        ca_bundle=ca_bundle,
    )


def parse_date(value):
    if not isinstance(value, str):
        raise ValueError("not a date")
    match = DATE_RE.fullmatch(value.strip())
    if not match:
        raise ValueError("unreadable date")
    year, month, day, hour, minute, second = (int(g) for g in match.groups()[:6])
    zone = match.group(7)
    offset = 0
    if zone and zone.upper() != "Z":
        digits = zone[1:].replace(":", "")
        offset = int(digits[:2]) * 60 + int(digits[2:])
        if zone[0] == "-":
            offset = -offset
    moment = datetime(
        year,
        month,
        day,
        hour,
        minute,
        second,
        tzinfo=timezone(timedelta(minutes=offset)),
    )
    return int(moment.timestamp())


def format_mtime(mtime):
    return datetime.fromtimestamp(mtime, timezone.utc).isoformat()


def require(condition, message):
    if not condition:
        raise ArchiveError(message)


def is_name(value):
    return isinstance(value, str) and value not in ("", ".", "..") and "/" not in value


def is_relative_path(value):
    return isinstance(value, str) and all(is_name(p) for p in value.split("/"))


def site_folders(sites, libraries):
    folders = {}
    for site in sites:
        slug, parent = site["slug"], site["parent"]
        if parent is None:
            folders[slug] = [slug]
            continue
        taken = {name.casefold() for name in libraries.get(parent, ())}
        taken.add("_lists")
        name = f"{slug}-site" if slug.casefold() in taken else slug
        folders[slug] = folders[parent] + [name]
    return folders


def apply_shifts(uploads):
    shifts = []
    previous = None
    for upload in uploads:
        if upload.mtime is None:
            continue
        if previous is not None and upload.mtime <= previous:
            upload.mtime = previous + 1
            shifts.append(
                {
                    "path": upload.member,
                    "label": upload.label,
                    "date": upload.date,
                    "uploaded": format_mtime(upload.mtime),
                }
            )
        previous = upload.mtime
    return shifts


def build_archive(path, manifest, sizes, with_versions):
    require(isinstance(manifest, dict), "manifest.json is not an object")
    version = manifest.get("manifest_version")
    require(
        type(version) is int and version == MANIFEST_VERSION,
        f"unsupported manifest_version (expected {MANIFEST_VERSION})",
    )
    for name in ("sites", "files", "lists", "missing"):
        require(isinstance(manifest.get(name), list), f"manifest: {name} is not a list")
    undescribed = manifest.get("undescribed") or []
    require(isinstance(undescribed, list), "manifest: undescribed is not a list")
    source = manifest.get("source") or {}
    require(isinstance(source, dict), "manifest: source is not an object")
    library = None
    if source.get("scope") == "library":
        library = source.get("library")
        require(is_name(library), "manifest: invalid source.library")

    def member(value, where):
        require(isinstance(value, str) and value in sizes, f"{where}: not in archive")
        return value

    def sized(entry, value, where):
        member(value, where)
        require(
            entry.get("size") == sizes[value], f"{where}: size differs from archive"
        )
        return value

    def date(value, where):
        try:
            return parse_date(value)
        except ValueError:
            raise ArchiveError(f"{where}: unreadable date") from None

    sites = []
    for index, site in enumerate(manifest["sites"]):
        where = f"sites[{index}]"
        require(isinstance(site, dict), f"{where}: not an object")
        slug, parent = site.get("slug"), site.get("parent")
        require(is_name(slug), f"{where}: invalid slug")
        require(all(s["slug"] != slug for s in sites), f"{where}: duplicate slug")
        require(
            parent is None or any(s["slug"] == parent for s in sites),
            f"{where}: parent not listed before it",
        )
        sites.append({"slug": slug, "parent": parent})
    require(sites, "manifest: no site")

    libraries = {}
    for entry in manifest["files"]:
        if isinstance(entry, dict) and entry.get("kind") == "library_file":
            libraries.setdefault(entry.get("site"), set()).add(entry.get("container"))
    folders = site_folders(sites, libraries)

    jobs = []
    for index, entry in enumerate(manifest["files"]):
        where = f"files[{index}]"
        require(isinstance(entry, dict), f"{where}: not an object")
        site, kind = entry.get("site"), entry.get("kind")
        container, relative = entry.get("container"), entry.get("relative_path")
        require(site in folders, f"{where}: unknown site")
        require(kind in ("library_file", "list_attachment"), f"{where}: unknown kind")
        require(is_name(container), f"{where}: invalid container")
        require(is_relative_path(relative), f"{where}: invalid relative_path")
        current = sized(entry, entry.get("path"), f"{where}.path")
        modified = entry.get("modified")
        no_date = kind == "list_attachment" and modified is None
        mtime = None if no_date else date(modified, f"{where}.modified")
        versions = (entry.get("versions") or []) if with_versions else []
        require(isinstance(versions, list), f"{where}: versions is not a list")
        uploads = []
        for number, version_entry in enumerate(versions):
            vwhere = f"{where}.versions[{number}]"
            require(isinstance(version_entry, dict), f"{vwhere}: not an object")
            vpath = sized(version_entry, version_entry.get("path"), f"{vwhere}.path")
            created = version_entry.get("created")
            vmtime = date(created, f"{vwhere}.created")
            label = version_entry.get("label")
            uploads.append(Upload(vpath, sizes[vpath], vmtime, str(label), created))
        uploads.append(Upload(current, sizes[current], mtime, "current", modified))
        if kind == "library_file":
            target = folders[site] + [container] + relative.split("/")
            job_kind, group = "file", container
        else:
            target = folders[site] + ["_lists", container, "attachments"]
            target += relative.split("/")
            job_kind, group = "attachment", container
        job = Job(current, site, job_kind, group, target, uploads, no_date=no_date)
        job.shifts = apply_shifts(uploads)
        jobs.append(job)

    for index, entry in enumerate(manifest["lists"]):
        where = f"lists[{index}]"
        require(isinstance(entry, dict), f"{where}: not an object")
        site = entry.get("site")
        require(site in folders, f"{where}: unknown site")
        csv = member(entry.get("csv"), f"{where}.csv")
        name = posixpath.basename(posixpath.dirname(csv))
        require(is_name(name), f"{where}: invalid list folder")
        target = folders[site] + ["_lists", f"{name}.csv"]
        upload = Upload(csv, sizes[csv], None, "current", None)
        jobs.append(Job(csv, site, "csv", "_lists", target, [upload]))

    targets = set()
    for job in jobs:
        key = tuple(job.target)
        require(key not in targets, "two entries have the same destination path")
        targets.add(key)

    missing = []
    for index, entry in enumerate(manifest["missing"]):
        require(isinstance(entry, dict), f"missing[{index}]: not an object")
        missing.append(entry)
    described = []
    for index, entry in enumerate(undescribed):
        require(isinstance(entry, dict), f"undescribed[{index}]: not an object")
        described.append({"site": entry.get("site"), "path": entry.get("path")})

    tops = []
    for site in sites:
        if site["parent"] is None:
            top = folders[site["slug"]] + ([library] if library else [])
            tops.append((site["slug"], top))
    return Archive(path, sites, tops, jobs, missing, described, with_versions)


def open_archive(path, with_versions):
    try:
        with zipfile.ZipFile(path) as archive:
            sizes = {info.filename: info.file_size for info in archive.infolist()}
            if "manifest.json" not in sizes:
                raise ArchiveError("manifest.json not found in the archive")
            raw = archive.read("manifest.json")
    except (OSError, zipfile.BadZipFile):
        raise ArchiveError("cannot open the archive as a ZIP file") from None
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ArchiveError("manifest.json is not valid JSON") from None
    return build_archive(path, manifest, sizes, with_versions)


def name_rules(files=None):
    source = "server" if isinstance(files, dict) else "default"
    files = files if isinstance(files, dict) else {}

    def values(key):
        value = files.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            value = DEFAULT_FORBIDDEN[key]
        return [v for v in value if v]

    chunked = files.get("chunked_upload")
    max_chunk = chunked.get("max_size") if isinstance(chunked, dict) else None
    if type(max_chunk) is not int or max_chunk <= 0:
        max_chunk = None
    return NameRules(
        names=frozenset(v.lower() for v in values("forbidden_filenames")),
        basenames=frozenset(v.lower() for v in values("forbidden_filename_basenames")),
        characters=tuple(values("forbidden_filename_characters")),
        extensions=tuple(v.lower() for v in values("forbidden_filename_extensions")),
        max_chunk=max_chunk,
        source=source,
    )


def is_forbidden(name, rules):
    lower = name.lower()
    dot = lower.find(".", 1)
    basename = lower if dot == -1 else lower[:dot]
    return (
        lower in rules.names
        or basename in rules.basenames
        or any(character in name for character in rules.characters)
        or lower.endswith(rules.extensions)
    )


def forbidden_jobs(archive, rules):
    return [
        job
        for job in archive.jobs
        if any(is_forbidden(segment, rules) for segment in job.target)
    ]


def job_counts(job):
    counts = dict.fromkeys(COUNTERS, 0)
    if job.kind == "csv":
        counts["csv"] = 1
    else:
        counts["files" if job.kind == "file" else "attachments"] = 1
        counts["versions"] = len(job.uploads) - 1
    counts["shifted"] = len(job.shifts)
    counts["no_date"] = int(job.no_date)
    return counts


def add_counts(totals, site, counts):
    current = totals.setdefault(site, dict.fromkeys(COUNTERS, 0))
    for name in COUNTERS:
        current[name] = current.get(name, 0) + counts[name]


def empty_sites(archive):
    used = {job.site for job in archive.jobs}
    return [site["slug"] for site in archive.sites if site["slug"] not in used]


def print_report(archive, counts, forbidden):
    print("Report:")
    extra = ("forbidden_name", "missing", "undescribed")
    total = dict.fromkeys(COUNTERS + extra, 0)
    for site in archive.sites:
        slug = site["slug"]
        line = dict(counts.get(slug) or dict.fromkeys(COUNTERS, 0))
        line["forbidden_name"] = sum(1 for job in forbidden if job.site == slug)
        line["missing"] = sum(1 for m in archive.missing if m.get("site") == slug)
        line["undescribed"] = sum(
            1 for u in archive.undescribed if u.get("site") == slug
        )
        for name in total:
            total[name] += line.get(name, 0)
        print(f"  {slug}: " + ", ".join(f"{n} {line.get(n, 0)}" for n in total))
    print("  total: " + ", ".join(f"{n} {v}" for n, v in total.items()))
    print(f"  empty sites (no file and no list): {len(empty_sites(archive))}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Slice:
    def __init__(self, reader, length):
        self.reader = reader
        self.remaining = length

    def read(self, size=-1):
        if self.remaining <= 0:
            return b""
        if size is None or size < 0 or size > self.remaining:
            size = self.remaining
        data = self.reader.read(size)
        self.remaining -= len(data)
        return data

    def close(self):
        pass


class ChunkReader:
    def __init__(self, archive, member):
        self.archive = archive
        self.member = member
        self.stream = None
        self.position = 0

    def body(self, offset, length):
        def factory():
            if self.stream is None or self.position != offset:
                self.close()
                self.stream = self.archive.open(self.member)
                self.stream.seek(offset)
                self.position = offset
            return Slice(self, length), length

        return factory

    def read(self, size):
        data = self.stream.read(size)
        self.position += len(data)
        return data

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


def network_problem(error):
    if isinstance(error, TimeoutError):
        return f"network error (timeout after {TIMEOUT} s)"
    return "network error"


def mtime_accepted(headers):
    return (headers.get("X-OC-MTime") or "").strip().lower() == "accepted"


class WebDAV:
    def __init__(self, config, retry_delays=None, sleep=None):
        context = ssl.create_default_context(cafile=config.ca_bundle or None)
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context), NoRedirect()
        )
        token = f"{config.user}:{config.password}".encode("utf-8")
        self.auth = "Basic " + base64.b64encode(token).decode("ascii")
        user = urllib.parse.quote(config.user, safe="")
        self.base_url = config.url
        self.files_root = f"{config.url}/remote.php/dav/files/{user}"
        self.uploads_root = f"{config.url}/remote.php/dav/uploads/{user}"
        self.retry_delays = RETRY_DELAYS if retry_delays is None else retry_delays
        self.sleep = sleep or time.sleep

    def file_url(self, segments):
        quoted = (urllib.parse.quote(s, safe="") for s in segments)
        return self.files_root + "".join("/" + s for s in quoted)

    def _send(self, method, url, headers, body):
        stream = None
        try:
            data = None
            if body is not None:
                data, length = body()
                if hasattr(data, "read"):
                    stream = data
                headers = {**headers, "Content-Length": str(length)}
            request = urllib.request.Request(
                url, data=data, headers=headers, method=method
            )
            try:
                with self.opener.open(request, timeout=TIMEOUT) as response:
                    return response.status, response.headers, response.read()
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, error.headers, error.read()
        finally:
            if stream is not None:
                stream.close()

    def request(self, method, url, headers=None, body=None):
        headers = {**(headers or {}), "Authorization": self.auth}
        attempts = len(self.retry_delays) + 1
        for attempt in range(attempts):
            status = None
            try:
                status, response_headers, content = self._send(
                    method, url, headers, body
                )
            except ssl.SSLCertVerificationError:
                raise DavError(f"{method}: server certificate not trusted") from None
            except urllib.error.URLError as error:
                if isinstance(error.reason, ssl.SSLCertVerificationError):
                    raise DavError(
                        f"{method}: server certificate not trusted"
                    ) from None
                problem = network_problem(error.reason)
            except (OSError, http.client.HTTPException) as error:
                problem = network_problem(error)
            else:
                if status < 500:
                    return status, response_headers, content
                problem = f"status {status}"
            if attempt + 1 == attempts:
                raise DavError(
                    f"{method} failed after {attempts} attempts ({problem})", status
                )
            delay = self.retry_delays[attempt]
            print(
                f"{method}: {problem}, retry {attempt + 1}/{attempts - 1} in {delay} s",
                file=sys.stderr,
                flush=True,
            )
            self.sleep(delay)

    def expect(self, method, status, accepted):
        if status not in accepted:
            raise DavError(f"{method} returned {status}", status)

    def propfind(self, segments):
        status, _, content = self.request(
            "PROPFIND",
            self.file_url(segments),
            {"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            lambda: (PROPFIND_BODY, len(PROPFIND_BODY)),
        )
        return status, content

    def last_modified(self, segments):
        status, content = self.propfind(segments)
        if status != 207:
            return None
        try:
            node = ET.fromstring(content).find(".//{DAV:}getlastmodified")
        except ET.ParseError:
            return None
        if node is None or not node.text:
            return None
        try:
            return int(email.utils.parsedate_to_datetime(node.text).timestamp())
        except (TypeError, ValueError):
            return None

    def capabilities(self):
        url = f"{self.base_url}/ocs/v2.php/cloud/capabilities?format=json"
        headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
        try:
            status, _, content = self.request("GET", url, headers)
        except DavError:
            return None
        if status != 200:
            return None
        try:
            data = json.loads(content.decode("utf-8"))
            files = data["ocs"]["data"]["capabilities"]["files"]
        except (UnicodeDecodeError, ValueError, KeyError, TypeError):
            return None
        return files if isinstance(files, dict) else None

    def mkcol(self, segments):
        status, _, _ = self.request("MKCOL", self.file_url(segments))
        self.expect("MKCOL", status, (201, 405))
        return status == 201

    def delete(self, segments):
        status, _, _ = self.request("DELETE", self.file_url(segments))
        self.expect("DELETE", status, (200, 204, 404))

    def put(self, archive, segments, upload):
        headers = {"Content-Type": "application/octet-stream"}
        if upload.mtime is not None:
            headers["X-OC-MTime"] = str(upload.mtime)
        status, response_headers, _ = self.request(
            "PUT",
            self.file_url(segments),
            headers,
            lambda: (archive.open(upload.member), upload.size),
        )
        self.expect("PUT", status, (200, 201, 204))
        if upload.mtime is not None and not mtime_accepted(response_headers):
            raise DavError("PUT: modification date not accepted by the server")

    def chunked_put(self, archive, segments, upload, chunk_size):
        target = self.file_url(segments)
        name = urllib.parse.quote(f"zip_to_nextcloud-{uuid.uuid4().hex}", safe="")
        folder = f"{self.uploads_root}/{name}"
        status, _, _ = self.request("MKCOL", folder, {"Destination": target})
        self.expect("MKCOL", status, (201,))
        total = {"Destination": target, "OC-Total-Length": str(upload.size)}
        reader = ChunkReader(archive, upload.member)
        try:
            offsets = range(0, upload.size, chunk_size)
            for number, offset in enumerate(offsets, start=1):
                length = min(chunk_size, upload.size - offset)
                status, _, _ = self.request(
                    "PUT",
                    f"{folder}/{number}",
                    {**total, "Content-Type": "application/octet-stream"},
                    reader.body(offset, length),
                )
                self.expect("PUT", status, (201, 204))
            headers = dict(total)
            if upload.mtime is not None:
                headers["X-OC-Mtime"] = str(upload.mtime)
            status, response_headers, _ = self.request(
                "MOVE", f"{folder}/.file", headers
            )
            self.expect("MOVE", status, (201, 204))
        except Exception:
            self.discard(folder)
            raise
        finally:
            reader.close()
        if upload.mtime is not None and not mtime_accepted(response_headers):
            if self.last_modified(segments) != upload.mtime:
                raise DavError("MOVE: modification date not applied by the server")

    def discard(self, folder):
        try:
            self.request("DELETE", folder)
        except DavError:
            pass


def state_path_for(archive_path):
    base, extension = os.path.splitext(archive_path)
    if extension.lower() != ".zip":
        base = archive_path
    return base + ".nextcloud_state.json"


def load_state(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, UnicodeDecodeError, ValueError):
        raise RefusedError("the state file cannot be read") from None
    if not isinstance(state, dict) or state.get("state_version") != STATE_VERSION:
        raise RefusedError("the state file has an unknown format")
    return state


def save_state(path, state):
    temporary = path + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def new_state(archive, destination):
    return {
        "state_version": STATE_VERSION,
        "archive": os.path.basename(archive.path),
        "destination": destination,
        "with_versions": archive.with_versions,
        "complete": False,
        "in_progress": None,
        "done": [],
        "counts": {},
        "shifts": [],
        "no_date": [],
        "forbidden_name": [],
        "missing": archive.missing,
        "undescribed": archive.undescribed,
        "empty_sites": empty_sites(archive),
    }


def check_state(state, destination, archive):
    if state.get("destination") != destination:
        raise RefusedError("the state file was made for another destination")
    started = state.get("with_versions")
    if not isinstance(started, bool):
        raise RefusedError(
            "the state file does not say whether past versions were uploaded "
            "(made by an earlier version of this script)"
        )
    if started != archive.with_versions:
        option = "with" if started else "without"
        raise RefusedError(
            f"the import was started {option} --with-versions: "
            f"run it again {option} --with-versions"
        )


def check_account(client):
    status, _ = client.propfind([])
    if status in (401, 403):
        raise ConfigError(
            f"authentication refused ({status}): check NC_USER and NC_APP_PASSWORD"
        )
    if status != 207:
        raise DavError(f"PROPFIND of the account returned {status}", status)
    return status


def read_rules(client, config, chunk_size):
    rules = name_rules(client.capabilities())
    if rules.source == "server":
        print("capabilities: read")
    else:
        print("capabilities: unreadable, default forbidden names used")
    if rules.max_chunk is not None:
        print(f"maximum chunk size: {rules.max_chunk / MIB:g} MiB")
        if chunk_size > rules.max_chunk:
            raise ConfigError(
                f"--chunk-size {chunk_size // MIB} exceeds the server's maximum "
                f"chunk size ({rules.max_chunk / MIB:g} MiB, "
                "files.chunked_upload.max_size)"
            )
    if any(is_forbidden(segment, rules) for segment in config.dest):
        raise RefusedError("the destination contains a name forbidden by the server")
    return rules


def run_dry_run(archive, chunk_size):
    forbidden = forbidden_jobs(archive, name_rules())
    keys = {job.key for job in forbidden}
    counts = {}
    chunked = 0
    for job in archive.jobs:
        if job.key in keys:
            continue
        add_counts(counts, job.site, job_counts(job))
        chunked += sum(1 for upload in job.uploads if upload.size > chunk_size)
    print("Dry run: nothing uploaded; forbidden names checked with the default lists.")
    print_report(archive, counts, forbidden)
    print(f"  chunked uploads: {chunked}")
    return 0


def run_check(config, archive, chunk_size):
    client = WebDAV(config)
    status = check_account(client)
    print(f"account: {status}")
    rules = read_rules(client, config, chunk_size)
    if config.dest:
        status, _ = client.propfind(config.dest)
        print(
            f"destination: {status}" + (" (will be created)" if status == 404 else "")
        )
        if status not in (207, 404):
            return 1
    if archive is None:
        return 0
    destination = client.file_url(config.dest)
    state = load_state(state_path_for(archive.path))
    if state is not None:
        check_state(state, destination, archive)
        print("state file: present, same destination and options")
    for slug, top in archive.tops:
        if any(is_forbidden(segment, rules) for segment in top):
            print(f"site {slug}: folder name forbidden by the server")
            continue
        status, _ = client.propfind(config.dest + top)
        exists = status == 207
        print(f"site {slug}: folder {'exists' if exists else 'absent'}")
        if exists and state is None:
            raise RefusedError(
                f"the folder of site {slug} already exists in the destination"
            )
    forbidden = forbidden_jobs(archive, rules)
    print(f"archive: {len(archive.jobs) - len(forbidden)} entries to upload")
    print(f"forbidden names: {len(forbidden)} entries not uploaded")
    return 0


def run_import(config, archive, chunk_size):
    state_path = state_path_for(archive.path)
    client = WebDAV(config)
    destination = client.file_url(config.dest)
    state = load_state(state_path)
    if state is not None:
        check_state(state, destination, archive)
    check_account(client)
    rules = read_rules(client, config, chunk_size)
    forbidden = forbidden_jobs(archive, rules)
    forbidden_keys = {job.key for job in forbidden}

    made = set()

    def ensure(segments, refuse_existing=False, slug=None):
        for end in range(1, len(segments) + 1):
            prefix = tuple(segments[:end])
            if prefix in made:
                continue
            created = client.mkcol(list(prefix))
            if not created and refuse_existing and end == len(segments):
                raise RefusedError(
                    f"the folder of site {slug} already exists in the destination; "
                    "import refused without a state file"
                )
            made.add(prefix)

    ensure(config.dest)
    for slug, top in archive.tops:
        if not any(is_forbidden(segment, rules) for segment in top):
            ensure(config.dest + top, refuse_existing=state is None, slug=slug)
    if state is None:
        state = new_state(archive, destination)
    state["forbidden_name"] = [job.key for job in forbidden]
    save_state(state_path, state)

    done = set(state["done"])
    pending = [
        job
        for job in archive.jobs
        if job.key not in done and job.key not in forbidden_keys
    ]
    skipped = len(done - forbidden_keys)
    print(
        f"{len(pending)} entries to upload from {len(archive.sites)} sites"
        + (f" ({skipped} already done)" if skipped else "")
        + (f", {len(forbidden)} with a forbidden name" if forbidden else "")
    )
    total = len(archive.jobs) - len(forbidden)
    with zipfile.ZipFile(archive.path) as zf:
        for position, job in enumerate(pending, start=skipped + 1):
            target = config.dest + job.target
            try:
                if state["in_progress"] == job.key:
                    client.delete(target)
                state["in_progress"] = job.key
                save_state(state_path, state)
                ensure(target[:-1])
                for upload in job.uploads:
                    if upload.size > chunk_size:
                        client.chunked_put(zf, target, upload, chunk_size)
                    else:
                        client.put(zf, target, upload)
            except DavError as error:
                raise DavError(
                    f"{error} (site {job.site}, {job.group}; "
                    "entry named in_progress in the state file)",
                    error.status,
                ) from None
            state["done"].append(job.key)
            state["in_progress"] = None
            state["shifts"].extend(job.shifts)
            if job.no_date:
                state["no_date"].append(job.key)
            add_counts(state["counts"], job.site, job_counts(job))
            save_state(state_path, state)
            print(f"[{position}/{total}] {job.site} / {job.group}", flush=True)
    state["complete"] = True
    save_state(state_path, state)
    print_report(archive, state["counts"], forbidden)
    return 0


def chunk_size_arg(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if not 5 <= number <= 5000:
        raise argparse.ArgumentTypeError("must be between 5 and 5000")
    return number


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Import a sharepoint_to_zip archive into Nextcloud."
    )
    parser.add_argument("archive", nargs="?", help="archive made by sharepoint_to_zip")
    parser.add_argument("--dest", help="destination folder (default: NC_DEST)")
    parser.add_argument("--with-versions", action="store_true")
    parser.add_argument("--env-file")
    parser.add_argument("--chunk-size", type=chunk_size_arg, default=100)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if args.archive is None and not args.check:
        parser.error("the archive is required (except with --check)")
    return args


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    try:
        args = parse_args(argv)
    except SystemExit as exit_:
        return exit_.code if isinstance(exit_.code, int) else 2
    try:
        archive = None
        if args.archive is not None:
            archive = open_archive(args.archive, args.with_versions)
        chunk_size = args.chunk_size * MIB
        if args.dry_run:
            return run_dry_run(archive, chunk_size)
        config = load_config(
            args.env_file or ".env", args.env_file is not None, environ, args.dest
        )
        if args.check:
            return run_check(config, archive, chunk_size)
        return run_import(config, archive, chunk_size)
    except (ConfigError, ArchiveError, RefusedError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except DavError as error:
        print(f"error: {error}", file=sys.stderr)
        if not args.check:
            print(
                "import stopped: run the same command again to resume", file=sys.stderr
            )
        return 1
    except KeyboardInterrupt:
        print("interrupted: run the same command again to resume", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"error: unexpected {type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
