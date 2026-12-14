# SharePoint ZIP to Nextcloud

Imports an archive made by `sharepoint_to_zip` into a Nextcloud folder, over WebDAV: files with their SharePoint dates, list attachments, and lists as CSV. Past versions are not uploaded by default, because the server deletes them (see [Limits](#limits)): they stay in the archive. One SharePoint site becomes one folder; subsites become subfolders of their parent.

It reads the archive through its `manifest.json` only and never calls SharePoint.

## Requirements

- Python 3.10 or later, standard library only.
- An archive from `sharepoint_to_zip` (`manifest_version` 1). Any other version is refused.
- A Nextcloud account and an app password for it (see [App password](#app-password)).

## App password

Scripts cannot log in through the single sign-on (EMS account) used in the browser: they need an app password, created once per account.

1. Log in to Nextcloud in the browser.
2. Click your avatar (top right), then **Personal settings**.
3. Click **Security** in the left menu.
4. In **Devices & sessions**, type a name (e.g. `zip_to_nextcloud`) and click **Create new app password**.
5. Copy the **username** and **password** shown. The username may differ from your login: it is the one to put in `NC_USER`.

To check the username: in **Files**, **Files settings** (bottom left) shows the WebDAV address, `https://<host>/remote.php/dav/files/<username>/`.

If there is no **Create new app password** button, app passwords are disabled for your account: ask the Nextcloud administrators.

The app password gives full access to the account. Keep it in `.env` only, never in the repository, and revoke it in **Devices & sessions** when the import is over.

## Configuration

Copy `.env.example` to `.env` and fill it in. `.env` is ignored by Git; keep it private (`chmod 600 .env`).

| Variable | Required | Description |
|---|---|---|
| `NC_URL` | yes | Nextcloud address, e.g. `https://cloud.example.org` |
| `NC_USER` | yes | Username shown with the app password |
| `NC_APP_PASSWORD` | yes | App password |
| `NC_DEST` | no | Default destination folder in the account, e.g. `ShareCan/imports`. Overridden by `--dest`. Default: account root |
| `NC_CA_BUNDLE` | no | PEM CA bundle, for a server certificate from an internal CA. Empty: the system's CAs |

Environment variables take precedence over `.env`. TLS verification is never disabled.

`NC_URL` must use `https`; `http` is accepted only for `localhost`, `127.0.0.1` and `::1` (tests). An address with a user name or password (`https://user:pass@host`) is refused.

Check the connection (expected: `207`):

```bash
python zip_to_nextcloud.py --check
```

With an archive, `--check` also reads the archive and checks its site folder in the destination and its state file:

```bash
python zip_to_nextcloud.py ~/zips/wiescol_sicoronavirus.zip --check --dest ShareCan
```

## Usage

```bash
python zip_to_nextcloud.py <archive.zip> [options]
python zip_to_nextcloud.py [<archive.zip>] --check [options]
```

| Option | Default | Description |
|---|---|---|
| `--dest PATH` | `NC_DEST` | Destination folder in the account, created if missing |
| `--with-versions` | off | Also upload the past versions of each file. The server deletes those older than 10 to 60 days soon after the import (see [Limits](#limits)) |
| `--dry-run` | off | Print what would be uploaded (counts per site), no network call; forbidden names are checked with the default lists (see [Forbidden names](#forbidden-names)) |
| `--env-file PATH` | `./.env` | Configuration file |
| `--chunk-size MB` | `100` | Files above this size are sent in chunks of this size, in MiB: 5 to 5000, and at most the server's `chunked_upload.max_size` (code `2` above it) |
| `--check` | | Check the connection, the server's capabilities (forbidden names, maximum chunk size, `--chunk-size`) and the destination folder, upload nothing. The archive is optional: given, it is read and its site folder, state file and forbidden names are checked too |

Example:

```bash
python sharepoint_to_zip.py --root wiescol --site sicoronavirus --output ~/zips
python zip_to_nextcloud.py ~/zips/wiescol_sicoronavirus.zip --dest ShareCan
```

Console output is limited to site, library and list names and counts, never file contents or field values. During the import it prints one line per entry done, `[<n>/<total>] <site> / <library or list>` (`_lists` for the CSV files), and one line before each retry (method, error, attempt and delay).

Exit codes: `0` import complete, `1` import stopped on an error (run the same command again to resume), `2` invalid arguments, archive or configuration, or destination refused.

## Result in Nextcloud

```
<dest>/<site>/
├── <library>/<path in the library>      files (past versions with --with-versions)
├── _lists/<list>.csv                     one CSV per list
├── _lists/<list>/attachments/<item id>/<file>
└── <subsite>/                            same layout, nested as in SharePoint
```

- Folder names are the site folder names of the archive (`sites[].slug`); subsites are placed under their `parent`.
- `<list>` is the list's folder name in the archive, taken from the path of its CSV (`lists[].csv`), not its title.
- A subsite whose name equals a library of its parent, or `_lists`, gets the suffix `-site` (case-insensitive comparison; the libraries of a site are the `container` of its library files).
- With an archive made with `--library`, only `<dest>/<site>/<library>/` is created.
- The `.meta.json`, `.versions.json`, schemas, permissions and pages are not uploaded: they stay in the archive, which remains the complete record.

## How files are uploaded

For each entry of `files[]`:

1. With `--with-versions` only, each past version of `versions[]`, oldest first, is uploaded to the file's path (`PUT`) with `X-OC-MTime` set to its `created` date. Each upload over the previous one makes Nextcloud keep the previous content as a version, dated with its own modification date.
2. The current file is uploaded last (alone by default), with `X-OC-MTime` set to `modified`.
3. Nextcloud identifies a version by its date to the second: two uploads of the same file with the same date keep only one version. When a date is not later than the previous one of the same file, it is moved to one second after it, and the shift is counted in the report.

Dates without a time zone are read as UTC; the date and time may be separated by `T` or a space, and fractions of a second are truncated. The dates of the current files, and with `--with-versions` those of the past versions, are read before the first upload: an unreadable date refuses the archive (code `2`). Without `--with-versions`, the past versions are not read at all, so they cannot block the import. A response without `X-OC-MTime: accepted` stops the import.

List CSV files have no SharePoint date in the archive: their date is the import time. Attachments are uploaded with their `modified` date like other files; an attachment whose `modified` is `null` is uploaded without a date (so dated at the import time) and counted as `no_date` in the report. `modified` may be `null` only for attachments.

Files larger than `--chunk-size` use Nextcloud's chunked upload v2: chunks of `--chunk-size` sent to `/remote.php/dav/uploads/<user>/<id>/`, then a `MOVE` that assembles them, with `X-OC-MTime` on the `MOVE`. If the `MOVE` response has no `X-OC-MTime: accepted`, the file's `getlastmodified` is read (`PROPFIND`) and compared with the requested date: the import goes on if they are equal and stops (code `1`) otherwise. An upload interrupted mid-way is cancelled (`DELETE` of the upload folder).

Folders are created level by level (`MKCOL`); an existing folder (`405`) is accepted.

## Forbidden names

Before any upload, the script reads the server's capabilities (`GET /ocs/v2.php/cloud/capabilities`, section `files`) and checks every segment of every destination path (site and subsite folders, library, folders and file name):

| Capability | A name is forbidden when |
|---|---|
| `forbidden_filenames` | it equals one of them (case-insensitive) |
| `forbidden_filename_basenames` | its part before the first dot (not counting a leading dot) equals one of them (case-insensitive): `con` forbids `con` and `CON.txt` |
| `forbidden_filename_characters` | it contains one of them |
| `forbidden_filename_extensions` | it ends with one of them (case-insensitive) |

An entry with a forbidden name, in its own name or in one of its folders, is not uploaded and not renamed: it is counted as `forbidden_name` in the report and its path in the archive is listed in the state file. A destination (`--dest`, `NC_DEST`) containing a forbidden name is refused (code `2`).

If the capabilities cannot be read, the default lists are used: `.htaccess`; `con`, `prn`, `aux`, `nul`, `com0` to `com9`, `lpt0` to `lpt9`; `\ / < > : " | ? *`; names ending with a space, `.`, `.part` or `.filepart`. A list missing from readable capabilities is replaced by its default list. `--dry-run` always uses the default lists.

`chunked_upload.max_size` is the server's maximum chunk size: a `--chunk-size` above it is refused (code `2`). Without it, the limit is 5000 MiB.

## Resume

Progress is saved after each file in `<archive>.nextcloud_state.json`, next to the archive (`wiescol_sicoronavirus.nextcloud_state.json` for `wiescol_sicoronavirus.zip`): destination URL, `--with-versions` or not, files done, version date shifts, attachments without date, entries with a forbidden name, missing entries, undescribed files, empty sites.

- Running the same command again skips the files done. A file interrupted during its upload is deleted in Nextcloud (to its trash bin) and uploaded again, from its first version with `--with-versions`, so that its history is not duplicated.
- Without a state file, the import is refused if `<dest>/<site>` already exists, to avoid mixing two imports. For an archive made with `--library`, the folder checked is `<dest>/<site>/<library>`, so that several libraries of a site can be imported into the same destination.
- A state file made for another destination is refused.
- A state file made with the other value of `--with-versions` is refused (code `2`): the message says whether the import was started with or without it. A state file that does not record it (made by an earlier version of this script) is refused too.
- A failed call is retried 3 times (after 5, 15 and 45 s) on network errors and `5xx`, then the import stops with code `1`. A request without a response within 300 s (no data sent or received for that long) is a network error.

## Report

At the end, the console and the state file give, per site: files, versions, CSV and attachments uploaded, version dates shifted, attachments without date (`no_date`), entries not uploaded because of a forbidden name (`forbidden_name`), the archive's `missing` entries (files or versions SharePoint could not provide, never uploaded) and its `undescribed` files (in the archive without metadata, never uploaded). The console gives their counts; the state file lists the paths of the `missing` entries, of the `undescribed` files, of the attachments without date and of the entries with a forbidden name.

Every site of the archive has its line, with zeros when nothing was uploaded. Sites with no file and no list in the archive are counted on a last line (`empty sites`) and listed in the state file (`empty_sites`); no folder is created for them, unless one of their subsites needs it.

## Limits

Verified on the EMS Nextcloud (14/12/2026):

- **Dates**: kept for current files and, with `--with-versions`, past versions (`X-OC-MTime` accepted, versions shown with their SharePoint month).
- **Authors**: not kept. Every version is attributed to the account that runs the import. The SharePoint authors stay in the archive (`.versions.json`, `.meta.json`).
- **Version expiry**: past versions are deleted by the server soon after the import. Versions dated 400 and 60 days back were deleted within 40 minutes; versions dated 10 days and 1 day back, and versions of the day, were kept. The age limit is between 10 and 60 days, so imported SharePoint versions, older than that, are lost. Past versions are therefore not uploaded by default (`--with-versions` uploads them anyway). The full history stays in the ZIP archive: the files of the past versions (`<file>.history/`), with their labels, dates, authors and comments (`.versions.json`, and `versions[]` in `manifest.json`). Keep the archive.
- **Version names**: not set. Naming a version failed on this instance, also in the web interface ("Impossible de définir l'étiquette de version"), most likely because the version had already been deleted by the server (see above). The SharePoint labels (`1.0`, `2.0`…) stay in the archive.

By design:

- **Permissions**: not imported. The destination folder has the importing account's permissions; share it in Nextcloud as needed.
- **Metadata columns** of libraries and **list items**: in the CSV and in the archive only, not as Nextcloud properties.
- **Missing entries** of the archive (e.g. workflow versions SharePoint returns a different file for) are not uploaded and are listed in the report.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `401` | Wrong `NC_USER` (compare with the WebDAV address) or app password, or app password revoked |
| `405` on a folder | The folder exists: accepted for subfolders, refused for `<dest>/<site>` (`<dest>/<site>/<library>` for an archive made with `--library`) without a state file |
| `507` | Quota exceeded |
| `--chunk-size … exceeds the server's maximum chunk size` | Use a `--chunk-size` at most the size given (the server's `files.chunked_upload.max_size`) |
| `forbidden_name` in the report | Names refused by the server (see [Forbidden names](#forbidden-names)): rename them in SharePoint or upload them by hand under another name; their paths are in the state file |
| No or fewer past versions in Nextcloud | Not uploaded without `--with-versions`; deleted by the server's version expiry (see [Limits](#limits)); or listed in `missing` |
| Certificate error | Set `NC_CA_BUNDLE` to the CA bundle of the server |

## Development

```bash
python3 -m unittest discover -s tests
black .
```

Tests use a local fake WebDAV server and make no call to a real Nextcloud.