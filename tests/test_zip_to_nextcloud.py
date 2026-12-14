import base64
import email.utils
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import zip_to_nextcloud as znc  # noqa: E402

USER = "alice"
PASSWORD = "S3cret-App-Pa55word"
TOKEN = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
FILES = f"/remote.php/dav/files/{USER}"
UPLOADS = f"/remote.php/dav/uploads/{USER}"
T0 = 1577836800  # 2020-01-01T00:00:00Z
CAPABILITIES = "/ocs/v2.php/cloud/capabilities"
STALL = 0
SERVER_FILES = {
    "forbidden_filenames": [".htaccess"],
    "forbidden_filename_basenames": [],
    "forbidden_filename_characters": ["/", "\\"],
    "forbidden_filename_extensions": [".filepart", ".part"],
    "chunked_upload": {"max_size": 100 * 1024 * 1024, "max_parallel_count": 5},
}


@dataclass
class Received:
    method: str
    raw: str
    path: str
    headers: dict
    body: bytes


@dataclass
class Fault:
    method: str
    match: str
    status: int
    times: int = -1
    after: int = 0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_any(self):
        fake = self.server.fake
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        headers = {k.lower(): v for k, v in self.headers.items()}
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        path = path.rstrip("/")
        received = Received(self.command, self.path, path, headers, body)
        with fake.lock:
            fake.requests.append(received)
            status, extra, payload = fake.respond(received)
        if status == STALL:
            time.sleep(fake.stall_seconds)
            return
        self.send_response(status)
        for key, value in extra.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_PUT = do_MKCOL = do_MOVE = do_DELETE = do_PROPFIND = handle_any


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


class FakeNextcloud:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []
        self.collections = {FILES, UPLOADS}
        self.files = {}
        self.faults = []
        self.accept_mtime = True
        self.accept_mtime_on_move = True
        self.move_mtime_offset = 0
        self.capabilities = dict(SERVER_FILES)
        self.stall_seconds = 0.5
        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.server.fake = self
        self.thread = threading.Thread(
            target=self.server.serve_forever, args=(0.05,), daemon=True
        )
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def file_path(self, *segments):
        return "/".join((FILES,) + segments)

    def of(self, method):
        return [r for r in self.requests if r.method == method]

    def respond(self, request):
        if request.headers.get("authorization") != f"Basic {TOKEN}":
            return 401, {}, b""
        for fault in self.faults:
            if fault.method == request.method and fault.match in request.path:
                if fault.after > 0:
                    fault.after -= 1
                elif fault.times != 0:
                    fault.times -= 1
                    return fault.status, {}, b""
        handler = getattr(self, "on_" + request.method.lower())
        return handler(request)

    def on_get(self, request):
        if request.path != CAPABILITIES or self.capabilities is None:
            return 404, {}, b""
        data = {"ocs": {"data": {"capabilities": {"files": self.capabilities}}}}
        return 200, {"Content-Type": "application/json"}, json.dumps(data).encode()

    def on_mkcol(self, request):
        if request.path in self.collections or request.path in self.files:
            return 405, {}, b""
        self.collections.add(request.path)
        return 201, {}, b""

    def on_put(self, request):
        existed = request.path in self.files
        mtime = request.headers.get("x-oc-mtime")
        self.files[request.path] = (request.body, int(mtime) if mtime else T0)
        extra = {}
        if mtime and self.accept_mtime:
            extra["X-OC-MTime"] = "accepted"
        return (204 if existed else 201), extra, b""

    def on_move(self, request):
        folder = request.path[: -len("/.file")]
        names = [p for p in self.files if p.startswith(folder + "/")]
        names.sort(key=lambda p: int(p.rsplit("/", 1)[1]))
        content = b"".join(self.files.pop(p)[0] for p in names)
        self.collections.discard(folder)
        destination = request.headers["destination"]
        target = urllib.parse.unquote(urllib.parse.urlsplit(destination).path)
        mtime = request.headers.get("x-oc-mtime")
        stamp = int(mtime) + self.move_mtime_offset if mtime else T0
        self.files[target] = (content, stamp)
        extra = {}
        if mtime and self.accept_mtime_on_move:
            extra["X-OC-MTime"] = "accepted"
        return 201, extra, b""

    def on_delete(self, request):
        prefix = request.path + "/"
        removed = False
        for store in (self.files, self.collections):
            for path in [p for p in store if p == request.path or p.startswith(prefix)]:
                removed = True
                if isinstance(store, dict):
                    del store[path]
                else:
                    store.discard(path)
        return (204 if removed else 404), {}, b""

    def on_propfind(self, request):
        if request.path in self.collections:
            stamp = T0
        elif request.path in self.files:
            stamp = self.files[request.path][1]
        else:
            return 404, {}, b""
        date = email.utils.formatdate(stamp, usegmt=True)
        payload = (
            '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
            f"<d:href>{request.raw}</d:href><d:propstat><d:prop>"
            f"<d:getlastmodified>{date}</d:getlastmodified>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
            "</d:response></d:multistatus>"
        ).encode()
        return 207, {"Content-Type": "application/xml"}, payload


def site(slug, parent=None):
    return {
        "slug": slug,
        "dir": f"sites/{slug}",
        "server_relative_url": f"/{slug}",
        "url": f"https://sp.example/{slug}",
        "title": slug,
        "parent": parent,
    }


def lib_file(site_slug, container, relative, content, modified, versions=(), kind=None):
    return {
        "kind": kind or "library_file",
        "site": site_slug,
        "container": container,
        "relative_path": relative,
        "content": content,
        "modified": modified,
        "versions": list(versions),
    }


def attachment(site_slug, list_name, relative, content, modified):
    return lib_file(
        site_slug, list_name, relative, content, modified, kind="list_attachment"
    )


def make_archive(
    directory,
    sites=None,
    files=(),
    lists=(),
    missing=(),
    undescribed=(),
    name="test.zip",
    version=1,
    library=None,
):
    sites = sites or [site("root")]
    entries = []
    members = {}
    for spec in files:
        if spec["kind"] == "library_file":
            base = f"sites/{spec['site']}/documents/{spec['container']}"
        else:
            base = f"sites/{spec['site']}/lists/{spec['container']}/attachments"
        path = f"{base}/{spec['relative_path']}"
        members[path] = spec["content"]
        versions = []
        for label, created, content in spec["versions"]:
            vpath = f"{path}.history/{label}"
            members[vpath] = content
            versions.append(
                {
                    "label": label,
                    "path": vpath,
                    "created": created,
                    "size": len(content),
                }
            )
        entries.append(
            {
                "site": spec["site"],
                "kind": spec["kind"],
                "container": spec["container"],
                "path": path,
                "relative_path": spec["relative_path"],
                "size": len(spec["content"]),
                "modified": spec["modified"],
                "versions": versions,
            }
        )
    list_entries = []
    for site_slug, folder, content in lists:
        csv = f"sites/{site_slug}/lists/{folder}/items.csv"
        members[csv] = content
        list_entries.append({"site": site_slug, "title": folder, "csv": csv, "rows": 1})
    manifest = {
        "manifest_version": version,
        "source": {
            "root": "r",
            "site": sites[0]["slug"],
            "scope": "library" if library else "site",
            "library": library,
            "include_subsites": not library,
        },
        "sites": sites,
        "files": entries,
        "lists": list_entries,
        "missing": list(missing),
        "undescribed": list(undescribed),
    }
    path = os.path.join(directory, name)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for member, content in members.items():
            archive.writestr(member, content)
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.env_file = os.path.join(self.dir, "empty.env")
        open(self.env_file, "w").close()
        self.fake = FakeNextcloud()
        self.environ = {
            "NC_URL": self.fake.url,
            "NC_USER": USER,
            "NC_APP_PASSWORD": PASSWORD,
        }
        patcher = mock.patch.object(znc, "RETRY_DELAYS", (0, 0, 0))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.outputs = []

    def tearDown(self):
        self.fake.close()
        self.tmp.cleanup()

    def run_main(self, *argv, environ=None):
        out, err = io.StringIO(), io.StringIO()
        argv = list(argv) + ["--env-file", self.env_file]
        with redirect_stdout(out), redirect_stderr(err):
            code = znc.main(argv, self.environ if environ is None else environ)
        self.outputs.append(out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def state(self, archive):
        with open(znc.state_path_for(archive), encoding="utf-8") as handle:
            return json.load(handle)

    def puts(self, *segments):
        path = self.fake.file_path(*segments)
        return [r for r in self.fake.of("PUT") if r.path == path]


class DateTests(unittest.TestCase):
    def test_formats(self):
        for value in (
            "2020-01-01T00:00:00Z",
            "2020-01-01T00:00:00+00:00",
            "2020-01-01T00:00:00",
            "2020-01-01 00:00:00",
            "2020-01-01T00:00:00.987Z",
            "2020-01-01T01:00:00+01:00",
        ):
            self.assertEqual(znc.parse_date(value), T0, value)

    def test_unreadable(self):
        for value in (None, "", "2020-13-01T00:00:00Z", "01/01/2020", 12):
            with self.assertRaises(ValueError):
                znc.parse_date(value)


class ConfigTests(unittest.TestCase):
    def test_env_file_and_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, ".env")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(
                    "# comment\n\nNC_URL=https://cloud.example.org/\n"
                    "NC_USER=fileuser\nNC_APP_PASSWORD='from file'\n"
                    "NC_DEST=from/file\n"
                )
            config = znc.load_config(path, True, {"NC_USER": "envuser"})
            self.assertEqual(config.url, "https://cloud.example.org")
            self.assertEqual(config.user, "envuser")
            self.assertEqual(config.password, "from file")
            self.assertEqual(config.dest, ["from", "file"])
            config = znc.load_config(path, True, {"NC_DEST": ""}, dest="a/b")
            self.assertEqual(config.dest, ["a", "b"])
            config = znc.load_config(path, True, {"NC_DEST": ""})
            self.assertEqual(config.dest, [])
            self.assertNotIn("from file", repr(config))

    def test_refused(self):
        base = {"NC_USER": "u", "NC_APP_PASSWORD": "p"}
        for url in (
            "http://cloud.example.org",
            "https://u:p@cloud.example.org",
            "ftp://localhost",
        ):
            with self.assertRaises(znc.ConfigError):
                znc.load_config("/nonexistent", False, {**base, "NC_URL": url})
        with self.assertRaises(znc.ConfigError):
            znc.load_config("/nonexistent", True, {**base, "NC_URL": "https://x"})
        with self.assertRaises(znc.ConfigError):
            znc.load_config("/nonexistent", False, {"NC_URL": "https://x"})
        for url in ("http://localhost:8080", "http://127.0.0.1", "http://[::1]"):
            znc.load_config("/nonexistent", False, {**base, "NC_URL": url})


class TreeTests(unittest.TestCase):
    def test_site_folders(self):
        sites = [
            {"slug": "root", "parent": None},
            {"slug": "sub", "parent": "root"},
            {"slug": "documents", "parent": "root"},
            {"slug": "_LISTS", "parent": "sub"},
            {"slug": "deep", "parent": "sub"},
        ]
        folders = znc.site_folders(sites, {"root": {"Documents"}})
        self.assertEqual(folders["sub"], ["root", "sub"])
        self.assertEqual(folders["documents"], ["root", "documents-site"])
        self.assertEqual(folders["_LISTS"], ["root", "sub", "_LISTS-site"])
        self.assertEqual(folders["deep"], ["root", "sub", "deep"])


class ImportTests(Base):
    def test_manifest_version_refused(self):
        archive = make_archive(self.dir, version=2)
        code, _, err = self.run_main(archive)
        self.assertEqual(code, 2)
        self.assertIn("manifest_version", err)
        self.assertEqual(self.fake.requests, [])

    def test_unreadable_date_refused(self):
        archive = make_archive(
            self.dir, files=[lib_file("root", "Docs", "a.txt", b"a", "yesterday")]
        )
        code, _, _ = self.run_main(archive)
        self.assertEqual(code, 2)
        self.assertEqual(self.fake.requests, [])

    def test_env_file_used(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )
        with open(self.env_file, "w", encoding="utf-8") as handle:
            handle.write(
                f"NC_URL={self.fake.url}\nNC_USER={USER}\n"
                f"NC_APP_PASSWORD={PASSWORD}\nNC_DEST=from file\n"
            )
        code, _, _ = self.run_main(archive, environ={"NC_DEST": "from env"})
        self.assertEqual(code, 0)
        self.assertEqual(len(self.puts("from env", "root", "Docs", "a.txt")), 1)

    def test_tree_with_subsites(self):
        archive = make_archive(
            self.dir,
            sites=[
                site("root"),
                site("sub", "root"),
                site("documents", "root"),
                site("_lists", "sub"),
            ],
            files=[
                lib_file("root", "Documents", "a.txt", b"a", "2020-01-01T00:00:00Z"),
                lib_file("sub", "Docs", "b.txt", b"b", "2020-01-01T00:00:00Z"),
                lib_file("documents", "Docs", "c.txt", b"c", "2020-01-01T00:00:00Z"),
                lib_file("_lists", "Docs", "d.txt", b"d", "2020-01-01T00:00:00Z"),
            ],
            lists=[("sub", "Tasks", b"x")],
        )
        code, out, _ = self.run_main(archive, "--dest", "imp")
        self.assertEqual(code, 0)
        files = self.fake.files
        self.assertIn(self.fake.file_path("imp", "root", "Documents", "a.txt"), files)
        self.assertIn(self.fake.file_path("imp", "root", "sub", "Docs", "b.txt"), files)
        self.assertIn(
            self.fake.file_path("imp", "root", "documents-site", "Docs", "c.txt"), files
        )
        self.assertIn(
            self.fake.file_path("imp", "root", "sub", "_lists-site", "Docs", "d.txt"),
            files,
        )
        self.assertIn(
            self.fake.file_path("imp", "root", "sub", "_lists", "Tasks.csv"), files
        )
        mkcols = [r.path for r in self.fake.of("MKCOL")]
        self.assertEqual(len(mkcols), len(set(mkcols)))
        self.assertIn("root: files 1", out)

    def test_upload_order_and_mtime(self):
        archive = make_archive(
            self.dir,
            files=[
                lib_file(
                    "root",
                    "Docs",
                    "f/report.docx",
                    b"current",
                    "2020-01-03T00:00:00Z",
                    versions=[
                        ("1.0", "2020-01-01 00:00:00", b"v1"),
                        ("2.0", "2020-01-02T00:00:00+00:00", b"v2"),
                    ],
                )
            ],
        )
        code, out, _ = self.run_main(archive, "--with-versions")
        self.assertEqual(code, 0)
        puts = self.puts("root", "Docs", "f", "report.docx")
        self.assertEqual([r.body for r in puts], [b"v1", b"v2", b"current"])
        self.assertEqual(
            [r.headers["x-oc-mtime"] for r in puts],
            [str(T0), str(T0 + 86400), str(T0 + 2 * 86400)],
        )
        self.assertIn("files 1, versions 2", out)
        state = self.state(archive)
        self.assertTrue(state["complete"])
        self.assertIsNone(state["in_progress"])

    def test_shifted_dates(self):
        archive = make_archive(
            self.dir,
            files=[
                lib_file(
                    "root",
                    "Docs",
                    "a.txt",
                    b"c",
                    "2019-12-31T00:00:00Z",
                    versions=[
                        ("1.0", "2020-01-01T00:00:00Z", b"1"),
                        ("2.0", "2020-01-01T00:00:00Z", b"2"),
                    ],
                )
            ],
        )
        code, out, _ = self.run_main(archive, "--with-versions")
        self.assertEqual(code, 0)
        mtimes = [r.headers["x-oc-mtime"] for r in self.puts("root", "Docs", "a.txt")]
        self.assertEqual(mtimes, [str(T0), str(T0 + 1), str(T0 + 2)])
        self.assertIn("shifted 2", out)
        shifts = self.state(archive)["shifts"]
        self.assertEqual([s["label"] for s in shifts], ["2.0", "current"])

    def test_mtime_not_accepted(self):
        self.fake.accept_mtime = False
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )
        code, _, err = self.run_main(archive)
        self.assertEqual(code, 1)
        self.assertIn("not accepted", err)

    def test_versions_not_sent_by_default(self):
        archive = make_archive(
            self.dir,
            files=[
                lib_file(
                    "root",
                    "Docs",
                    "a.txt",
                    b"c",
                    "2020-01-02T00:00:00Z",
                    versions=[("1.0", "2020-01-01T00:00:00Z", b"1")],
                )
            ],
        )
        code, out, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        puts = self.puts("root", "Docs", "a.txt")
        self.assertEqual([r.body for r in puts], [b"c"])
        self.assertEqual(puts[0].headers["x-oc-mtime"], str(T0 + 86400))
        self.assertIn("versions 0, csv 0, attachments 0, shifted 0", out)
        self.assertEqual(self.state(archive)["shifts"], [])

        code, out, _ = self.run_main(archive, "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("files 1, versions 0", out)
        code, out, _ = self.run_main(archive, "--dry-run", "--with-versions")
        self.assertEqual(code, 0)
        self.assertIn("files 1, versions 1", out)

    def test_version_dates_checked_only_with_versions(self):
        archive = make_archive(
            self.dir,
            files=[
                lib_file(
                    "root",
                    "Docs",
                    "a.txt",
                    b"c",
                    "2020-01-02T00:00:00Z",
                    versions=[("1.0", "not a date", b"1")],
                )
            ],
        )
        code, _, err = self.run_main(archive, "--with-versions", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("files[0].versions[0].created: unreadable date", err)
        code, _, err = self.run_main(archive, "--with-versions")
        self.assertEqual(code, 2)
        self.assertEqual(self.fake.requests, [])
        code, _, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        self.assertEqual([r.body for r in self.puts("root", "Docs", "a.txt")], [b"c"])

    def test_resume_with_the_other_versions_option(self):
        files = [
            lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z"),
            lib_file(
                "root",
                "Docs",
                "b.txt",
                b"b2",
                "2020-01-03T00:00:00Z",
                versions=[("1.0", "2020-01-02T00:00:00Z", b"b1")],
            ),
        ]
        archive = make_archive(self.dir, files=files)
        self.fake.faults.append(Fault("PUT", "b.txt", 500))
        self.assertEqual(self.run_main(archive)[0], 1)
        self.assertIs(self.state(archive)["with_versions"], False)
        self.fake.faults.clear()
        self.fake.requests.clear()
        code, _, err = self.run_main(archive, "--with-versions")
        self.assertEqual(code, 2)
        self.assertIn(
            "the import was started without --with-versions: "
            "run it again without --with-versions",
            err,
        )
        self.assertEqual(self.fake.requests, [])
        code, _, err = self.run_main(archive, "--check", "--with-versions")
        self.assertEqual(code, 2)
        self.assertIn("started without --with-versions", err)
        self.assertEqual(self.run_main(archive)[0], 0)

        other = make_archive(self.dir, files=files, name="other.zip")
        self.fake.collections.clear()
        self.fake.collections.update({FILES, UPLOADS})
        self.assertEqual(self.run_main(other, "--with-versions")[0], 0)
        self.assertIs(self.state(other)["with_versions"], True)
        code, _, err = self.run_main(other)
        self.assertEqual(code, 2)
        self.assertIn(
            "the import was started with --with-versions: "
            "run it again with --with-versions",
            err,
        )

    def test_state_without_versions_option_refused(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )
        self.assertEqual(self.run_main(archive)[0], 0)
        state = self.state(archive)
        del state["with_versions"]
        with open(znc.state_path_for(archive), "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        self.fake.requests.clear()
        code, _, err = self.run_main(archive)
        self.assertEqual(code, 2)
        self.assertIn("does not say whether past versions were uploaded", err)
        self.assertEqual(self.fake.requests, [])

    def test_no_versions_option_removed(self):
        archive = make_archive(self.dir)
        code, _, err = self.run_main(archive, "--no-versions")
        self.assertEqual(code, 2)
        self.assertIn("unrecognized arguments: --no-versions", err)
        self.assertEqual(self.fake.requests, [])

    def test_csv_and_attachments(self):
        archive = make_archive(
            self.dir,
            files=[
                attachment("root", "Annonces", "1/a.txt", b"a", "2020-01-01T00:00:00Z"),
                attachment("root", "Annonces", "2/b.txt", b"b", None),
            ],
            lists=[("root", "Annonces", b"csv")],
        )
        code, out, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        base = ("root", "_lists", "Annonces", "attachments")
        dated = self.puts(*base, "1", "a.txt")
        self.assertEqual(dated[0].headers["x-oc-mtime"], str(T0))
        undated = self.puts(*base, "2", "b.txt")
        self.assertNotIn("x-oc-mtime", undated[0].headers)
        csv = self.puts("root", "_lists", "Annonces.csv")
        self.assertEqual(csv[0].body, b"csv")
        self.assertNotIn("x-oc-mtime", csv[0].headers)
        self.assertIn("csv 1, attachments 2", out)
        self.assertIn("no_date 1", out)
        self.assertEqual(len(self.state(archive)["no_date"]), 1)

    def test_null_modified_refused_for_library_file(self):
        archive = make_archive(
            self.dir, files=[lib_file("root", "Docs", "a.txt", b"a", None)]
        )
        code, _, _ = self.run_main(archive)
        self.assertEqual(code, 2)

    def test_missing_and_undescribed(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
            missing=[
                {
                    "site": "root",
                    "kind": "file",
                    "path": "sites/root/documents/Docs/gone.pdf",
                    "reason": "not_downloaded",
                },
                {
                    "site": "root",
                    "kind": "version",
                    "path": "sites/root/documents/Docs/a.txt.history/0.1",
                    "reason": "not_downloaded",
                },
            ],
            undescribed=[{"site": "root", "path": "sites/root/documents/Docs/x"}],
        )
        code, out, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.fake.of("PUT")), 1)
        self.assertNotIn("gone", " ".join(r.path for r in self.fake.requests))
        self.assertIn("missing 2, undescribed 1", out)
        state = self.state(archive)
        self.assertEqual(len(state["missing"]), 2)
        self.assertEqual(
            state["undescribed"],
            [{"site": "root", "path": "sites/root/documents/Docs/x"}],
        )

    def test_special_names(self):
        name = "Café # 1 %.txt"
        archive = make_archive(
            self.dir,
            files=[
                lib_file(
                    "root", "Docs", f"Dossier été/{name}", b"a", "2020-01-01T00:00:00Z"
                )
            ],
        )
        code, _, _ = self.run_main(archive, "--dest", "Mes imports")
        self.assertEqual(code, 0)
        put = self.fake.of("PUT")[0]
        self.assertTrue(
            put.raw.endswith(
                "/Mes%20imports/root/Docs/Dossier%20%C3%A9t%C3%A9/"
                "Caf%C3%A9%20%23%201%20%25.txt"
            ),
            put.raw,
        )
        self.assertIn(
            self.fake.file_path("Mes imports", "root", "Docs", "Dossier été", name),
            self.fake.files,
        )

    def test_library_archive(self):
        files = [lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")]
        archive = make_archive(self.dir, files=files, library="Docs")
        self.fake.collections.add(self.fake.file_path("root"))
        code, _, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        self.assertIn(self.fake.file_path("root", "Docs", "a.txt"), self.fake.files)
        self.assertFalse(any("_lists" in r.path for r in self.fake.requests))

        other = make_archive(self.dir, files=files, library="Docs", name="o.zip")
        code, _, err = self.run_main(other)
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)

    def test_existing_folders(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )
        self.fake.collections.add(self.fake.file_path("d"))
        self.fake.collections.add(self.fake.file_path("d", "root"))
        code, _, err = self.run_main(archive, "--dest", "d")
        self.assertEqual(code, 2)
        self.assertIn("site root already exists", err)
        self.assertEqual(self.fake.of("PUT"), [])
        self.assertFalse(os.path.exists(znc.state_path_for(archive)))

    def test_subfolder_405_accepted(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )
        self.fake.collections.add(self.fake.file_path("d"))
        self.fake.collections.add(self.fake.file_path("d", "root", "Docs"))
        code, _, _ = self.run_main(archive, "--dest", "d")
        self.assertEqual(code, 0)
        self.assertIn(
            self.fake.file_path("d", "root", "Docs", "a.txt"), self.fake.files
        )

    def test_resume(self):
        archive = make_archive(
            self.dir,
            files=[
                lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z"),
                lib_file(
                    "root",
                    "Docs",
                    "b.txt",
                    b"b2",
                    "2020-01-03T00:00:00Z",
                    versions=[("1.0", "2020-01-02T00:00:00Z", b"b1")],
                ),
            ],
        )
        b_path = self.fake.file_path("d", "root", "Docs", "b.txt")
        self.fake.faults.append(Fault("PUT", b_path, 500, after=1))
        code, _, err = self.run_main(archive, "--dest", "d", "--with-versions")
        self.assertEqual(code, 1)
        self.assertIn("run the same command again", err)
        state = self.state(archive)
        self.assertEqual(state["done"], ["sites/root/documents/Docs/a.txt"])
        self.assertEqual(state["in_progress"], "sites/root/documents/Docs/b.txt")
        self.assertEqual(self.fake.files[b_path][0], b"b1")

        self.fake.faults.clear()
        self.fake.requests.clear()
        code, out, _ = self.run_main(archive, "--dest", "d", "--with-versions")
        self.assertEqual(code, 0)
        self.assertEqual(self.puts("d", "root", "Docs", "a.txt"), [])
        methods = [(r.method, r.body) for r in self.fake.requests if r.path == b_path]
        self.assertEqual(methods, [("DELETE", b""), ("PUT", b"b1"), ("PUT", b"b2")])
        self.assertIn("(1 already done)", out)
        self.assertIn("[2/2] root / Docs", out)
        self.assertNotIn("[1/2]", out)
        self.assertIn("root: files 2, versions 1", out)

        self.fake.requests.clear()
        code, _, err = self.run_main(archive, "--dest", "elsewhere")
        self.assertEqual(code, 2)
        self.assertIn("another destination", err)
        self.assertEqual(self.fake.requests, [])

    def test_retries_then_success(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )
        self.fake.faults.append(Fault("PUT", "a.txt", 503, times=2))
        code, out, err = self.run_main(archive)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.puts("root", "Docs", "a.txt")), 3)
        self.assertIn("PUT: status 503, retry 1/3 in 0 s\n", err)
        self.assertIn("PUT: status 503, retry 2/3 in 0 s\n", err)
        self.assertNotIn("retry 3/3", err)
        self.assertIn("[1/1] root / Docs", out)

    def test_retries_exhausted(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )
        self.fake.faults.append(Fault("PUT", "a.txt", 502))
        with mock.patch.object(znc, "RETRY_DELAYS", (5, 15, 45)), mock.patch.object(
            znc.time, "sleep"
        ) as sleep:
            code, _, err = self.run_main(archive)
        self.assertEqual(code, 1)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 15, 45])
        self.assertEqual(len(self.puts("root", "Docs", "a.txt")), 4)
        self.assertIn("after 4 attempts", err)

    def test_dry_run(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
            lists=[("root", "L", b"x")],
        )
        code, out, _ = self.run_main(archive, "--dry-run", environ={})
        self.assertEqual(code, 0)
        self.assertIn("root: files 1, versions 0, csv 1", out)
        self.assertEqual(self.fake.requests, [])
        self.assertFalse(os.path.exists(znc.state_path_for(archive)))

    def test_check(self):
        code, out, _ = self.run_main("--check", "--dest", "d")
        self.assertEqual(code, 0)
        self.assertIn("account: 207", out)
        self.assertIn("destination: 404 (will be created)", out)
        self.assertIn("capabilities: read", out)
        self.assertEqual({r.method for r in self.fake.requests}, {"PROPFIND", "GET"})

        archive = make_archive(self.dir)
        self.fake.collections.add(self.fake.file_path("d"))
        code, out, _ = self.run_main(archive, "--check", "--dest", "d")
        self.assertEqual(code, 0)
        self.assertIn("site root: folder absent", out)
        self.fake.collections.add(self.fake.file_path("d", "root"))
        code, _, _ = self.run_main(archive, "--check", "--dest", "d")
        self.assertEqual(code, 2)
        self.assertEqual({r.method for r in self.fake.requests}, {"PROPFIND", "GET"})

    def test_wrong_password(self):
        archive = make_archive(self.dir)
        code, _, err = self.run_main(
            archive, environ={**self.environ, "NC_APP_PASSWORD": "wrong"}
        )
        self.assertEqual(code, 2)
        self.assertIn("401", err)

    def test_password_never_written(self):
        archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )
        self.fake.faults.append(Fault("PUT", "a.txt", 500))
        self.assertEqual(self.run_main(archive)[0], 1)
        self.fake.faults.clear()
        self.assertEqual(self.run_main(archive)[0], 0)
        self.run_main("--check")
        self.run_main(archive, "--dry-run")
        self.run_main(archive, environ={**self.environ, "NC_URL": "http://x.org"})
        with open(znc.state_path_for(archive), encoding="utf-8") as handle:
            self.outputs.append(handle.read())
        for text in self.outputs:
            self.assertNotIn(PASSWORD, text)
            self.assertNotIn(TOKEN, text)


class ForbiddenNameTests(unittest.TestCase):
    def test_default_rules(self):
        rules = znc.name_rules()
        self.assertEqual(rules.source, "default")
        self.assertIsNone(rules.max_chunk)
        for name in (
            ".htaccess",
            ".HTACCESS",
            "CON",
            "con.txt",
            "Com1.tar.gz",
            "lpt9",
            "a\\b",
            "a<b",
            "a>b",
            "a:b",
            'x"y',
            "a|b",
            "q?",
            "a*b",
            "file.",
            "file ",
            "a.part",
            "b.FILEPART",
        ):
            self.assertTrue(znc.is_forbidden(name, rules), name)
        for name in ("console.txt", "contract", "a.partial", "acon", "com10", ".con"):
            self.assertFalse(znc.is_forbidden(name, rules), name)

    def test_server_rules(self):
        rules = znc.name_rules(
            {
                "forbidden_filenames": ["Secret.txt"],
                "forbidden_filename_basenames": ["FOO"],
                "forbidden_filename_characters": ["@"],
                "forbidden_filename_extensions": [".TMP"],
                "chunked_upload": {"max_size": 10},
            }
        )
        self.assertEqual(rules.source, "server")
        self.assertEqual(rules.max_chunk, 10)
        for name in ("secret.TXT", "foo.bar.doc", "Foo", "a@b", "x.tmp"):
            self.assertTrue(znc.is_forbidden(name, rules), name)
        for name in ("a:b", "con.txt", ".htaccess", "foo2.txt", "x.tmp.txt"):
            self.assertFalse(znc.is_forbidden(name, rules), name)

    def test_missing_or_invalid_lists(self):
        rules = znc.name_rules(
            {
                "forbidden_filename_characters": "@",
                "forbidden_filename_extensions": ["", ".x"],
                "chunked_upload": {"max_size": "big"},
            }
        )
        self.assertEqual(rules.characters, znc.name_rules().characters)
        self.assertEqual(rules.extensions, (".x",))
        self.assertEqual(rules.names, frozenset({".htaccess"}))
        self.assertIsNone(rules.max_chunk)
        self.assertFalse(znc.is_forbidden("ok.txt", rules))


class CapabilityTests(Base):
    def dated(self, relative, site_slug="root", container="Docs"):
        return lib_file(site_slug, container, relative, b"x", "2020-01-01T00:00:00Z")

    def test_forbidden_names_from_server(self):
        self.fake.capabilities = {
            "forbidden_filenames": ["Secret.txt"],
            "forbidden_filename_basenames": ["foo"],
            "forbidden_filename_characters": ["@"],
            "forbidden_filename_extensions": [".tmp"],
        }
        names = (
            "ok.txt",
            "a:b.txt",
            "Secret.TXT",
            "foo.bar.doc",
            "a@b.txt",
            "x.TMP",
            "dir@/in.txt",
        )
        archive = make_archive(
            self.dir,
            files=[self.dated(name) for name in names],
            lists=[("root", "List@", b"x")],
        )
        code, out, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        self.assertIn("capabilities: read", out)
        uploaded = sorted(r.path.rsplit("/", 1)[1] for r in self.fake.of("PUT"))
        self.assertEqual(uploaded, ["a:b.txt", "ok.txt"])
        self.assertFalse(any("@" in r.path for r in self.fake.requests))
        self.assertIn("files 2, versions 0, csv 0", out)
        self.assertIn("forbidden_name 6", out)
        state = self.state(archive)
        self.assertEqual(len(state["forbidden_name"]), 6)
        self.assertIn("sites/root/lists/List@/items.csv", state["forbidden_name"])
        self.assertTrue(state["complete"])

    def test_capabilities_unreadable(self):
        self.fake.capabilities = None
        archive = make_archive(
            self.dir,
            files=[
                self.dated(name)
                for name in ("ok.txt", "con.txt", "notes.part", "a:b.txt", "end.")
            ],
        )
        code, out, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        self.assertIn("capabilities: unreadable", out)
        self.assertEqual(len(self.fake.of("GET")), 1)
        self.assertEqual(len(self.fake.of("PUT")), 1)
        self.assertIn("forbidden_name 4", out)

    def test_forbidden_site_folder(self):
        self.fake.capabilities = {"forbidden_filename_basenames": ["nul"]}
        archive = make_archive(
            self.dir,
            sites=[site("root"), site("nul", "root")],
            files=[self.dated("a.txt"), self.dated("b.txt", "nul")],
        )
        code, out, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        self.assertFalse(any("/nul" in r.path for r in self.fake.requests))
        self.assertIn(
            "nul: files 0, versions 0, csv 0, attachments 0, shifted 0, "
            "no_date 0, forbidden_name 1",
            out,
        )

    def test_forbidden_destination(self):
        archive = make_archive(self.dir, files=[self.dated("a.txt")])
        code, _, err = self.run_main(archive, "--dest", "imports/old.part")
        self.assertEqual(code, 2)
        self.assertIn("destination contains a name forbidden", err)
        self.assertEqual(self.fake.of("MKCOL"), [])

    def test_dry_run_uses_default_lists(self):
        archive = make_archive(
            self.dir, files=[self.dated("ok.txt"), self.dated("aux.txt")]
        )
        code, out, _ = self.run_main(archive, "--dry-run", environ={})
        self.assertEqual(code, 0)
        self.assertIn("files 1", out)
        self.assertIn("forbidden_name 1", out)
        self.assertEqual(self.fake.requests, [])

    def test_chunk_size_above_server_maximum(self):
        self.fake.capabilities = {"chunked_upload": {"max_size": 50 * 1024 * 1024}}
        archive = make_archive(self.dir, files=[self.dated("a.txt")])
        code, _, err = self.run_main(archive)
        self.assertEqual(code, 2)
        self.assertIn(
            "--chunk-size 100 exceeds the server's maximum chunk size (50 MiB", err
        )
        self.assertEqual(self.fake.of("MKCOL"), [])
        self.assertEqual(self.fake.of("PUT"), [])
        self.assertFalse(os.path.exists(znc.state_path_for(archive)))
        code, _, _ = self.run_main(archive, "--chunk-size", "50")
        self.assertEqual(code, 0)

    def test_chunk_size_without_server_maximum(self):
        self.fake.capabilities = {}
        archive = make_archive(self.dir, files=[self.dated("a.txt")])
        code, out, _ = self.run_main(archive, "--chunk-size", "5000")
        self.assertEqual(code, 0)
        self.assertNotIn("maximum chunk size", out)

    def test_check_reports_chunk_maximum(self):
        self.fake.capabilities = {"chunked_upload": {"max_size": 50 * 1024 * 1024}}
        code, _, err = self.run_main("--check")
        self.assertEqual(code, 2)
        self.assertIn("exceeds the server's maximum chunk size", err)
        code, out, _ = self.run_main("--check", "--chunk-size", "50")
        self.assertEqual(code, 0)
        self.assertIn("maximum chunk size: 50 MiB", out)


class ProgressAndReportTests(Base):
    def test_one_line_per_finished_entry(self):
        archive = make_archive(
            self.dir,
            files=[
                lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z"),
                lib_file(
                    "root", "Docs", "secret name.txt", b"b", "2020-01-01T00:00:00Z"
                ),
            ],
            lists=[("root", "Tasks", b"x")],
        )
        code, out, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        progress = [line for line in out.splitlines() if line.startswith("[")]
        self.assertEqual(
            progress, ["[1/3] root / Docs", "[2/3] root / Docs", "[3/3] root / _lists"]
        )
        self.assertNotIn("secret name", out)

    def test_empty_sites_counted(self):
        archive = make_archive(
            self.dir,
            sites=[site("root"), site("empty", "root"), site("listonly", "root")],
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
            lists=[("listonly", "Tasks", b"x")],
        )
        code, out, _ = self.run_main(archive)
        self.assertEqual(code, 0)
        self.assertIn("  empty: files 0, versions 0, csv 0", out)
        self.assertIn("empty sites (no file and no list): 1", out)
        self.assertEqual(self.state(archive)["empty_sites"], ["empty"])
        code, out, _ = self.run_main(archive, "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("empty sites (no file and no list): 1", out)


class TimeoutTests(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(znc, "TIMEOUT", 0.1)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.archive = make_archive(
            self.dir,
            files=[lib_file("root", "Docs", "a.txt", b"a", "2020-01-01T00:00:00Z")],
        )

    def test_timeout_retried(self):
        self.fake.faults.append(Fault("PUT", "a.txt", STALL, times=1))
        code, out, err = self.run_main(self.archive)
        self.assertEqual(code, 0)
        self.assertIn("PUT: network error (timeout after 0.1 s), retry 1/3", err)
        self.assertEqual(len(self.puts("root", "Docs", "a.txt")), 2)
        self.assertIn("[1/1] root / Docs", out)

    def test_timeout_on_every_attempt(self):
        self.fake.faults.append(Fault("PUT", "a.txt", STALL))
        code, _, err = self.run_main(self.archive)
        self.assertEqual(code, 1)
        self.assertIn("failed after 4 attempts (network error (timeout", err)
        self.assertEqual(len(self.puts("root", "Docs", "a.txt")), 4)

    def test_timeout_on_other_methods(self):
        for method in ("PROPFIND", "GET", "MKCOL"):
            self.fake.faults.append(Fault(method, "/", STALL, times=1))
        code, _, err = self.run_main(self.archive)
        self.assertEqual(code, 0)
        self.assertIn("PROPFIND: network error (timeout", err)
        self.assertIn("GET: network error (timeout", err)
        self.assertIn("MKCOL: network error (timeout", err)


class ChunkedTests(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(znc, "MIB", 1024)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.content = bytes(range(256)) * 48 + b"tail"
        self.archive = make_archive(
            self.dir,
            files=[
                lib_file(
                    "root", "Docs", "big file.bin", self.content, "2020-01-01T00:00:00Z"
                )
            ],
        )
        self.target = self.fake.file_path("root", "Docs", "big file.bin")

    def test_chunked_upload(self):
        code, _, _ = self.run_main(self.archive, "--chunk-size", "5")
        self.assertEqual(code, 0)
        mkcol = [r for r in self.fake.of("MKCOL") if r.path.startswith(UPLOADS)]
        self.assertEqual(len(mkcol), 1)
        folder = mkcol[0].path
        self.assertTrue(mkcol[0].headers["destination"].endswith("big%20file.bin"))
        chunks = [r for r in self.fake.of("PUT") if r.path.startswith(folder)]
        self.assertEqual([r.path for r in chunks], [f"{folder}/{n}" for n in (1, 2, 3)])
        self.assertEqual([len(r.body) for r in chunks], [5120, 5120, 2052])
        move = self.fake.of("MOVE")[0]
        self.assertEqual(move.path, f"{folder}/.file")
        self.assertEqual(move.headers["x-oc-mtime"], str(T0))
        self.assertEqual(move.headers["oc-total-length"], str(len(self.content)))
        self.assertEqual(self.fake.files[self.target], (self.content, T0))
        self.assertEqual(self.fake.of("PROPFIND")[1:], [])

    def test_chunk_error_deletes_upload_folder(self):
        self.fake.faults.append(Fault("PUT", "/2", 500))
        code, _, _ = self.run_main(self.archive, "--chunk-size", "5")
        self.assertEqual(code, 1)
        folder = [r for r in self.fake.of("MKCOL") if r.path.startswith(UPLOADS)][0]
        self.assertEqual(self.fake.of("DELETE")[-1].path, folder.path)
        self.assertNotIn(self.target, self.fake.files)

    def test_chunk_retried(self):
        self.fake.faults.append(Fault("PUT", "/2", 503, times=1))
        code, _, _ = self.run_main(self.archive, "--chunk-size", "5")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.files[self.target], (self.content, T0))

    def test_move_without_header_checked_by_propfind(self):
        self.fake.accept_mtime_on_move = False
        code, _, _ = self.run_main(self.archive, "--chunk-size", "5")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.of("PROPFIND")[-1].path, self.target)

    def test_move_without_header_wrong_date(self):
        self.fake.accept_mtime_on_move = False
        self.fake.move_mtime_offset = 7
        code, _, err = self.run_main(self.archive, "--chunk-size", "5")
        self.assertEqual(code, 1)
        self.assertIn("not applied", err)

    def test_small_file_not_chunked(self):
        code, _, _ = self.run_main(self.archive, "--chunk-size", "100")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.of("MOVE"), [])


if __name__ == "__main__":
    unittest.main()
