# Google Drive Audit CLI

CLI utility for auditing Google Shared Drives. It scans files, analyzes permissions, and exports the results to YAML and CSV.

## Features
- Connects to a specific Google Shared Drive.
- Scans all files and folders (excluding trashed).
- Reconstructs folder structure and paths.
- Analyzes permissions (public access, domain access, inheritance).
- Checks for policy violations (e.g., public files outside `public` folders).
- Exports data to `drive_audit.yml`, `files.csv`, and `permissions.csv`.

## Requirements
- Python 3.11+
- Google Service Account with access to the target Shared Drive.

## Installation

1.  **Clone the repository**:
    ```bash
    git clone https://github.com/popstas/google-drive-access
    cd google-drive-access
    ```

2.  **Install dependencies**:
    ```bash
    pip install -r requirements.txt
    # OR using pyproject.toml
    pip install .
    ```

3.  **Configuration**:
    - Create a `data` directory.
    - Place your Service Account JSON key in `data/service-account.json`.
    - Ensure `data/config.yml` is configured correctly (or use CLI args).

## Usage

Basic usage with default config:
```bash
python -m src.drive_audit.main --config data/config.yml
```

Override Drive ID and Root Folder ID:
```bash
python -m src.drive_audit.main --drive-id <YOUR_DRIVE_ID> --root-folder-id <YOUR_ROOT_FOLDER_ID>
```

## Configuration (`data/config.yml`)
```yaml
lang: "en"

# Logging configuration
# Available levels: DEBUG, INFO, WARNING, ERROR, CRITICAL
logLevel: "INFO"

google:
  # Service-account or authorized-user OAuth JSON.
  credentials_file: "data/service-account.json"

drive:
  id: "0AGx8QKiHWRvbUk9PVA"
  root_folder_id: "ROOT_FOLDER_ID" # Defaults to drive_id if not specified
  root_folder_name: "Clients"
  writer_subdir: ""   # subfolder to grant writer access via /share_folder

scan:
  include_trashed: false
  include_shortcuts: true
  collect_permissions: true
  collect_permissions_max_level: null  # null = all depths; N = only depths <= N (1 = client folders only)
  public_subdir: "public"

cache_timeouts:
  list_folder_children: 3600  # cache folder children for 1 hour (seconds)

compare:
  ignore_public_subdir: false  # If true, ignore public_subdir folder itself, but not its children
  normalize_file_names: false  # If true, normalize file/folder names by replacing forbidden characters with '_'
  ignore_format_differences: false  # If true, ignore format mismatches in comparison (same file, different format)
  ignore_duplicate_suffixes: false  # If true, ignore duplicate suffixes like (1), (2), etc. in file names
  ignore_folders: []  # List of folder names to ignore (only folders with children are ignored)
  ignore_empty_folders: false  # If true, ignore empty folders (folders containing no files) in comparisons

commands:
  move_files_to_public_folder:
    file_match:
      - ".*?KP.*?"
      - "^Public Report\\.csv$"
    mimeType_match:
      - "application/vnd.google-apps.spreadsheet"
      - "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
  move_files_csv:
    csv_file: "data/move_files.csv"

output:
  dir: "./data"
  yaml_file: "drive_audit.yml"
  files_csv: "files.csv"
  permissions_csv: "permissions.csv"

planfix:
  getChildTasks:
    url: https://api.example.com/tasks
    token: skldjfh
  getManager:
    url: https://api.example.com/manager
    token: skldjfh
  getClientTask:
    url: https://api.example.com/client-task
    token: skldjfh
  updateContact:
    url: https://api.example.com/update-contact
    token: skldjfh
  contactList:   # who holds a folder; required to grant access to folders and to share files
    url: https://example.planfix.com/rest/contact/list
    token: skldjfh
  contactListMaxAgeHours: 24   # how old that list may be next to a fresh contact card; 0 - off
  allowedSharedFolders: {}   # <FOLDER_ID>: [contact_id, ...]
  deniedFolders: []   # [<FOLDER_ID>, ...] service folders, never granted
  role: "writer"

http:
  port: 7587
  token: skldjfh
```

Set `collect_permissions` to `false` if you only need the file list and want to skip fetching sharing permissions to reduce API calls. Permissions exports will be empty when collection is disabled.

Set `collect_permissions_max_level` to an integer to fetch permissions only for files/folders up to that depth under `root_folder_id` (`1` covers only the first-level client folders, `2` adds one level deeper, etc.). Leave it as `null` to fetch permissions for every file. Ignored when `collect_permissions` is `false`.

Set `public_subdir` to the name of a public-facing subfolder you want to enforce under the target folder when using the HTTP server. If the subfolder does not exist, the server will create it and share it publicly (anyone with the link, reader access).

Set `drive.writer_subdir` to the name of a subfolder inside each client folder that `/share_folder` should grant writer access to. The subfolder must already exist — the endpoint does not create it.

Folder child listings are cached per folder for `cache_timeouts.list_folder_children` seconds (default 1 hour) to reduce repeated API calls. The cache is cleared automatically after files are moved between folders. Set the timeout to `0` to disable caching.

## Logging

The project uses [Loguru](https://github.com/Delgan/loguru) for logging, which provides:
- **Colorized console output** with automatic formatting
- **Automatic file rotation** when log files reach 10 MB
- **Compression** of old log files (ZIP format)
- **Retention** of logs for 30 days
- **Rich exception tracking** with full stack traces

Logs are written to:
- `data/app.log` - Main application logs (for CLI and HTTP server)
- `data/move_files_to_public_folder.log` - Logs for the move_files_to_public_folder command
- `data/move_files_csv.log` - Logs for the move_files_csv command
- `data/compare_files.log` - Logs for the compare_files command

Configure the log level in `config.yml` using the `logLevel` field (DEBUG, INFO, WARNING, ERROR, CRITICAL). You can also use the `--debug` flag with CLI commands to enable DEBUG level logging.

Localization:

- Set the top-level `lang` to `en` (default) or `ru` to localize HTTP responses.
- If an unsupported language is provided, the server falls back to English.

## Commands

### move_files_to_public_folder

Move files that sit at the second level of the shared drive (directly inside each client folder under the configured `drive.root_folder_id`) into that client's `public_subdir` when their names match any of the regular expressions listed in `commands.move_files_to_public_folder.file_match` (case-insensitive). When `commands.move_files_to_public_folder.mimeType_match` is provided, a file must match **both** a filename regex and one of the listed MIME types to be moved. (CamelCase `mimeType_match` is also accepted for backward compatibility, but `mime_type_match` is preferred.)

- Uses `ensure_public_subdir` to create and share the public folder **inside each client folder** if it does not exist.
- Writes command logs to `data/move_files_to_public_folder.log` alongside console output.
- Respects the `--dry-run` flag to log intended moves without changing Google Drive.

Run the command:

```bash
python -m drive_audit.commands --config data/config.yml move_files_to_public_folder --dry-run
```

### move_files_csv

Move an explicit set of files listed in a comma-separated manifest (see `data/move_files.csv`). Each manifest row must include `file_name`, `file_id`, and `dest_folder` (target folder ID inside Google Drive). An optional `source_folder` column can help operators review the origin.

- Reads the manifest path from `commands.move_files_csv.csv_file` (overridable via `--csv-file`).
- Uses the provided `dest_folder` directly; public subfolders are not discovered automatically.
- Writes command logs to `data/move_files_csv.log`.
- Supports `--dry-run` to preview all moves without changing Google Drive.

Run the command:

```bash
python -m drive_audit.commands --config data/config.yml move_files_csv --dry-run
```

### compare_files

Compare two CSV exports (such as those produced by `files.csv`) by their `location` column and write the rows that only exist in
one file. Outputs are written to `data/compare_only_new.csv` (rows unique to the new CSV) and `data/compare_only_old.csv` (rows
unique to the old CSV). When comparing, Google-native files and their Office exports are treated as the same item (for example,
`/Client/File` with mime type `application/vnd.google-apps.document` matches `/Client/File.docx`).

Configuration options in `compare` section:
- `ignore_public_subdir`: If true, ignore the public_subdir folder itself (but not its children) in comparisons.
- `normalize_file_names`: If true, normalize file/folder names by replacing forbidden characters with '_'.
- `ignore_format_differences`: If true, ignore format mismatches (same file, different format).
- `ignore_duplicate_suffixes`: If true, ignore duplicate suffixes like (1), (2), etc. in file names.
- `ignore_folders`: List of folder names to ignore. Folders matching names in this list and all their children (files and subfolders) are ignored.
- `ignore_empty_folders`: If true, ignore empty folders (folders containing no files) in comparisons.

Run the command:

```bash
python -m drive_audit.commands --config data/config.yml compare_files data/files_old.csv data/files_new.csv
```

### drive_links_info

Retrieve folder information from Google Drive for URLs listed in a CSV file. This command reads a CSV file with Google Drive folder URLs, extracts the folder IDs, retrieves metadata from the Google Drive API, and saves the results to a new CSV file.

**Caching**: Folder metadata is cached for 3600 seconds (1 hour) by default to improve performance when re-running the command. Cache files are stored in `data/cache/folder_metadata/`.

**All original CSV columns are preserved in the output**, along with the following new columns added:
- `source_row`: Row number from the input CSV (added as the first column)
- `folder_id`: Extracted Google Drive folder ID
- `folder_name`: Name of the folder from Google Drive
- `mime_type`: MIME type of the folder
- `parents`: Parent folder IDs
- `created`: Creation timestamp
- `modified`: Last modification timestamp
- `viewed`: Last viewed timestamp
- `size_bytes`: Size in bytes (if applicable)
- `owner_emails`: Comma-separated list of owner email addresses
- `last_modifying_user_email`: Email of the last user who modified the folder
- `permissions_count`: Number of permissions on the folder
- `web_view_link`: Web link to view the folder
- `error`: Error message (only included if errors occurred)

Note: Rows with empty URLs are still included in the output with empty Drive metadata fields.

Run the command:

```bash
python -m drive_audit.commands --config data/config.yml drive_links_info \
  --csv-file data/contacts-with-google-folder.csv \
  --column "Ссылка на Google Drive папку клиента" \
  --output data/drive_links_info.csv \
  --cache-timeout 3600
```

All arguments are optional and have default values as shown above. Set `--cache-timeout 0` to disable caching.

### filter_permissions

Filter an exported `permissions.csv` by exact `permission_email` matches and write the matching rows to a new CSV. This is a local operation and does not call the Google Drive API.

Run the command:

```bash
python -m drive_audit.commands filter_permissions \
  --emails email@host1.com,email2@example.com \
  --csv-save data/filtered.csv
```

Optional input override:

```bash
python -m drive_audit.commands filter_permissions \
  --emails email@host1.com,email2@example.com \
  --csv-file data/permissions.csv \
  --csv-save data/filtered.csv
```

### moderate_delete

Moderated, reversible deletion driven only by a marker in the current file or
folder name. By default the case-insensitive marker token is `+delete`. It may
be appended directly (`report+delete`) or placed before an extension
(`report +delete.docx`), but it does not match a longer alphanumeric word such
as `+deleted`.
Comments are not read. Approved items are moved to the **trash** (reversible),
never hard-deleted, and every deletion is recorded in the Sheet and a CSV report.

Configure the command under `commands.moderate_delete` in `data/config.yml` (see `data/config.example.yml`):

```yaml
commands:
  moderate_delete:
    sheet_id: "<GOOGLE_SHEET_ID>"
    name_marker: "+delete"
    scan_roots: ["<FOLDER_ID>"]                # empty uses drive.root_folder_id
    scan_interval_seconds: 300                 # used by the watch action
    max_per_run: 200
    report_csv: "deletions-report.csv"
    allow_folder_delete: false                 # explicit opt-in for recursive folder trash
    use_activity_api: true                     # capture rename actor/time
    allowed_renamer_domains:                   # exact email domains; empty/missing allows all
      - "example.com"
```

The configured identity needs **Editor** access on the Sheet (it creates the
`pending`/`deleted` tabs on first run) and the **Content manager** role on a
Shared Drive to trash files. `credentials_file` accepts either service-account
JSON or an authorized-user OAuth JSON containing the required granted scopes.

`scan_roots` limits traversal to descendants of explicit folder IDs. The scanner
does not enumerate unrelated Drive content and does not use the general folder
cache, so removing `+delete` is observed on the next successful scan. The row is
marked `marker_removed` and its approval is cleared. Re-adding the marker queues
the item again with a blank approval.

The scan after an apply removes completed `trashed`, `rejected`,
`already_trashed`, and `duplicate` rows from `pending`. Deletion audit rows
remain in `deleted`. If a completed item is marked again, it is queued as a new
`pending` row with a blank decision.

With `use_activity_api: true`, Drive Activity `activity.query` finds the latest
rename whose `newTitle` equals the current marked name; People API resolves the
actor. When People returns an empty external profile, the resolver can use
Drive's `lastModifyingUser` only if its modification timestamp matches the
rename event within five seconds. The Sheet records separate moderator-facing
name and email columns; the raw People resource is kept in a hidden technical
column. If `allowed_renamer_domains` is missing or empty, marked names from all
resolved or unresolved actors are accepted. A non-empty list allows only exact,
case-insensitive email-domain matches and enables fail-closed filtering during
both scan and apply. For example, `example.com` accepts `user@example.com` but
not `user@sub.example.com`. This requires Drive Activity API, People API, and
one of:

- service-account scopes `drive.activity.readonly` + `directory.readonly` with
  domain-wide delegation through `delegated_user`;
- authorized-user scopes `drive.activity.readonly`, `userinfo.email`, and
  `userinfo.profile` in `credentials_file` (without `delegated_user`).

Workflow:

```bash
# Synchronize once
python -m drive_audit.commands --config data/config.yml moderate_delete scan

# Or keep scanning at scan_interval_seconds until Ctrl+C
python -m drive_audit.commands --config data/config.yml moderate_delete watch

# A reviewer selects approve=yes (or types 1/да), then previews apply
python -m drive_audit.commands --config data/config.yml moderate_delete apply

# Trash approved, still-current and in-scope items
python -m drive_audit.commands --config data/config.yml moderate_delete apply --apply

python -m drive_audit.commands --config data/config.yml moderate_delete report
```

The queue is formatted for moderation: `approve`, `status`, old/current names,
type, link, actor, and rename time appear first. The first two columns and the
header row are frozen, filters and approval dropdowns are enabled, pending/error
states are highlighted, and technical IDs are hidden at the right. A recognized
previous queue schema is migrated automatically without losing approvals;
unknown custom schemas still fail closed.

The visible approval choices are `yes` and `no`. Typed aliases `1`/`да` mean
`yes`, while `0`/`нет` mean `no`. A real apply changes an explicit refusal to
`status=rejected`, clears the decision cell, removes complete `+delete` tokens
from the live Drive name, and never trashes that item. If removal would leave
an empty name, the latest non-empty previous name is restored from the verified
rename event, with the queue's `previous_name` as a fallback.

`apply` treats the Sheet as untrusted input. Immediately before trashing it
re-fetches metadata and verifies the marker, configured Drive/folder ancestry,
current trash state, `canTrash`, folder policy, and strict renamer domain. Folder
deletion is blocked by default; an approved folder and its approved descendant
are refused as an overlap conflict. Restore mistakes from Drive's trash. See
`skills/google-drive-access/references/moderate-delete.md` for the command
reference and `docs/moderate-delete-setup.md` for the credential-safe setup
guide for a human operator working with an agent.

## Testing and coverage

Install test dependencies with the optional `test` extras and run pytest with coverage enabled:

```bash
pip install .[test]
pytest --cov=src --cov-report=term --cov-report=xml
```

Coverage results are uploaded to Coveralls automatically via the `test` GitHub Actions workflow.

## HTTP server endpoints

The HTTP server (see `src/drive_audit/server.py`) exposes authenticated endpoints for managing client folders. All successful responses use HTTP status 200 and include an `answer` field.

- `POST /set_client_folder_access` — Grants access to an existing folder using Planfix task context.
  - Body fields: always requires `contact_id` and `folder_url`. Provide `task_id` and `assignee_id` to override the client task lookup; otherwise the handler uses `planfix.getClientTask` for the contact to determine the task and assignees.
  - Behavior: loads child tasks from Planfix, collects assignee Google accounts (from the provided task or the client task), optionally ensures the configured `public_subdir` exists under the target folder, and grants the configured Planfix role to those accounts.
  - Folder location: when `drive.drive_id` is set, the folder must live on that shared drive. A folder in someone's My Drive or on another shared drive is refused with `folder_outside_drive` before anything is changed — the service account can see such a folder but cannot manage its access. A folder the service account cannot see returns `folder_not_found`. The same check applies to `/share_folder` and `/create_client_folder`.
  - Client folder only: the folder must sit directly in the root of `drive.drive_id` (the drive root itself, nested folders and files are refused), and no other Planfix contact may have it in the folder field (823). Holders are looked up with `planfix.contactList` (REST `contact/list`, every contact with a filled field; the list is kept in memory, but only to grant a contact its own folder: for 10 minutes on its own, then up to `planfix.contactListMaxAgeHours` (default 24, `0` - off) when the contact's card, read at request time (`GET contact/{id}`, the `planfix.contactList.url` with `/list` replaced by the id), links the folder; a card that cannot be read counts as no confirmation. A refusal is always decided on a fresh full list. A grant of a contact's own folder may therefore miss another holder added within that time); if that lookup fails or is not configured, access is refused. Known duplicates go to `planfix.allowedSharedFolders` (`<FOLDER_ID>: [contact_id, ...]`), which lets through a listed contact when all holders are listed. The check runs before anything is changed: here, in `/share_folder`, and in `/create_client_folder` when the folder already exists. When the folder is shared with a listed duplicate contact, the answer says so and names both contacts. Service folders that are not client folders (the drive root holds them too) go to `planfix.deniedFolders` (`[<FOLDER_ID>, ...]`, empty by default): such a folder is refused with `service_folder` on all three routes before Planfix is asked who holds it, even if the requesting contact has it recorded.
  - Link sharing: the folder itself is opened to `anyone` only when `share_file.public_client_folder` is `true` (default `false`). Such a permission never expires — Google Drive supports `expirationTime` on `user` and `group` permissions only — so leaving it on makes every serviced client folder permanently reachable by link. Use `/share_folder` with an explicit `public_access` when a public link is genuinely needed.
- `POST /create_client_folder` — Creates a client folder and applies access based on the client's Planfix task.
  - Body fields: `contact_id`, `folder_name`.
  - Behavior: looks up the client's task via `planfix.getClientTask`. If no task is found, returns `"Client task not found"`. If a folder with the same name already exists under the configured root folder, returns `"Folder already exists"`. Otherwise, creates the folder under the configured root folder, ensures the `public_subdir` if configured, and grants access using the task's assignees and child tasks.
- `POST /share_folder` — Grants writer access to a named subfolder inside the client folder.
  - Body fields: `contact_id`, `folder_url`. Optional: `email` (direct grant, skips Planfix lookup), `task_id` + `assignee_id` (override Planfix lookup; both must be provided together), `public_access` (role string, e.g. `"writer"`, `"reader"`, `"commenter"` — grants "anyone with the link" permission with that role; `true` defaults to `"reader"`), `lang`.
  - Behavior: requires `drive.writer_subdir` to be set in config. Finds the subfolder by that name inside the folder identified by `folder_url`, verifies it is a direct child folder of the client folder, then grants the configured role to the resolved accounts. When `public_access` is provided, also grants "anyone with the link" permission to the subfolder with the specified role. The `public_subdir` is not created inside this subfolder.
  - Error responses: `writer_subdir_not_configured`, `unable_extract_folder_id`, `subfolder_not_found`, `subfolder_not_a_folder`, `subfolder_not_child`, `folder_outside_drive`, `folder_not_found`, `not_client_folder`, `service_folder`, `folder_of_other_client`.

- `POST /create_order_folder` — Creates `<client folder>/Переводы/<task number>` for a finished translation and lets the translator edit that folder only.
  - Body fields: `contact_id`, `folder_url` (the client folder), `task_id` (a whole number above zero). Optional: `email` (the translator's Google accounts, a comma-separated string or a list), `lang`. Planfix is not asked for assignees.
  - Behavior: runs the client folder checks of `/set_client_folder_access` first, then finds or creates the two folders (a repeated call creates nothing) and grants the configured role on the order folder to each account that cannot edit it yet (an inherited `writer`, `fileOrganizer` or `organizer` counts; a `reader` or `commenter` does not). No `anyone` permission is created, and `public_subdir` is not created. Without accounts the folders are created and the answer asks to fill in the Google account.
  - Response: `answer`, `folder_id`, `folder_url`, `granted_accounts`, `existing_accounts`.
  - Each grant is appended to `<output.dir>/order_folders.csv`; `remove_access --csv-file <that file>` takes the access off. If the file cannot be opened, nothing is granted.
  - Error responses: `missing_fields`, `bad_task_id`, `unable_extract_folder_id`, `folder_not_found`, `folder_outside_drive`, `not_client_folder`, `service_folder`, `folder_of_other_client`, `rate_limit_exceeded`, `internal_server_error`.
- `POST /share_file` — Opens one document, or the folder of one order, to "anyone with the link".
  - Body fields: `document_url`, optional `contact_id`.
  - Behavior: resolves the file id from the url, checks the file lives in the configured shared drive and inside a client folder (below), and grants an `anyone` permission with the role and expiry from the `share_file` config section. A file that already has an `anyone` permission is left as is.
  - Folder of one order: with `share_file.order_folders: true` (default `false`) a folder link opens that folder to "anyone with the link", always for commenting (`commenter`, whatever `share_file.role` says) and without expiry; a folder already open for viewing is raised to `commenter`. Required: `contact_id`; the folder lies inside this contact's client folder (the owner check below); it is not the client folder itself; it has no subfolders, unless it is a folder of translations. Each opened folder is appended to `<output.dir>/shared_folders.csv` before the permission is created; `remove_access --csv-file <that file>` closes them. Subfolders added later are opened too.
  - Folder of translations: `<client folder>/Переводы` and `<client folder>/Переводы/<task number>` (a number-named folder) are opened with subfolders, and all of them become visible. `Переводы` must have no permission of its own, only inherited ones (an `anyone` `reader` or `commenter` link aside): whoever may rename another folder of the client into `Переводы` holds such a grant. A `Переводы` folder shared by hand is treated as any other folder.
  - Otherwise documents only: a link pointing at a folder is refused with `share_file_is_folder`. An `anyone` permission on a folder exposes everything inside it, now and later, and it cannot be time-boxed — that is the leak found in client folders on 15.08.2026.
  - Owner check: the route climbs from the file to the folder lying directly in the drive root (at most 30 levels). It refuses a file under any `planfix.deniedFolders` folder (`service_folder`), a file in the drive root or in a top folder no contact links to (`file_folder_without_client`), and, when `contact_id` is sent, a folder recorded for another client (`file_of_other_client`; duplicates from `planfix.allowedSharedFolders` pass). Without `contact_id` (absent, `""` or `null`) only the service folder and "some contact holds it" checks run, and a warning is logged. A Planfix or Drive failure refuses. A refusal changes no permissions: an already open file stays open.
  - Error responses: `unable_extract_file_id`, `share_file_not_found`, `share_file_outside_drive`, `share_file_is_folder`, `service_folder`, `file_folder_without_client`, `file_of_other_client`, `folder_outside_drive`; for order folders also `share_folder_without_contact`, `share_folder_is_client_folder`, `share_folder_has_subfolders`.

The `/set_client_folder_access`, `/share_folder` and `/create_order_folder` endpoints accept an optional `lang` field (`"en"` or `"ru"`) to override the server's default response language for that request.

## Output
Files are saved to the `output.dir` (default `./data`):
- `drive_audit.yml`: Hierarchical structure and full details.
- `files.csv`: Flat list of files with policy flags.
- `permissions.csv`: Detailed permission records.

## Claude Code Skill

A Claude Code skill at `skills/google-drive-access/SKILL.md` maps natural-language tasks ("compare two scans", "find authors on inactive folders") to the right CLI command or standalone script. Per-command runbooks live in `skills/google-drive-access/references/`; detailed Russian use-cases remain in `data/use-cases/`.

To use it, copy or symlink `skills/google-drive-access/` into `~/.claude/skills/`.
