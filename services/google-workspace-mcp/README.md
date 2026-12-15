# google-workspace-mcp

Read-only Gmail and Drive of one Google Workspace account, for an agent behind the gateway. It is
opt-in (`default: false`): `plugins: auto` never enables it.

The server is [taylorwilsdon/google_workspace_mcp](https://github.com/taylorwilsdon/google_workspace_mcp)
(PyPI `workspace-mcp`), run from its published image, pinned by tag and digest in `plugin.yaml`.

## What it covers, and what it does not

| Security monitoring need | Covered |
|---|---|
| Mail of one account: search, read messages and threads, list labels (for example Google's security alert mail to an administrator) | Yes |
| Drive files of one account: search, list, read content, read sharing permissions, check public access | Yes |
| Login audit events (Admin SDK Reports) | No |
| Admin audit events (Admin SDK Reports) | No |
| Users, admin roles, 2-step verification status (Admin SDK Directory) | No |
| Alert Center | No |
| Gmail settings such as forwarding rules and filters | No |
| Any account other than the one configured | No |

The Admin SDK side is not covered because no server that offers it met the bar for a container
that holds a Workspace credential:

- Google's own remote Workspace MCP servers (Gmail, Drive, Docs, Sheets, Slides, Calendar, Chat,
  Tasks, People) include no Admin SDK, Reports, Directory or Alert Center server
  ([Configure the Google Workspace MCP servers](https://developers.google.com/workspace/guides/configure-mcp-servers)).
- The open-source servers that read the Reports and Directory APIs are young single-maintainer
  projects with no adoption to speak of and no published image. They were not shipped.

Until that changes, read audit events, users and alerts in the Admin console.

## Read-only by three locks

1. **The gateway allowlist.** `allowed_tools` in `plugin.yaml` names the only tools LiteLLM lists
   and the only tools it will call. A call to any other tool is refused with 403.
2. **Read-only scopes.** The service account is delegated two scopes, both read-only (below), so
   Google refuses a write whatever the server asks for.
3. **The server's read-only mode.** `WORKSPACE_MCP_READ_ONLY=true`: the server registers no tool
   that needs a write scope, and only the Gmail and Drive tool groups are loaded.

## Create the credential

You need a Google Cloud project and a Workspace super administrator.

1. In Google Cloud, enable the **Gmail API** and the **Google Drive API** in the project.
2. **IAM & Admin > Service accounts**: create a service account used for nothing else. Grant it no
   project role. Under **Keys**, add a JSON key and download it.
3. Copy the service account's **Client ID** (its details page, under **Advanced settings**).
4. In the Google Admin console, as a super administrator:
   **Security > Access and data control > API controls > Manage Domain Wide Delegation > Add new**
   ([Control API access with domain-wide delegation](https://knowledge.workspace.google.com/admin/apps/control-api-access-with-domain-wide-delegation)).
   Enter the Client ID and exactly these two OAuth scopes, then **Authorize**:

   ```
   https://www.googleapis.com/auth/gmail.readonly
   https://www.googleapis.com/auth/drive.readonly
   ```

   `gmail.readonly` is "View your email messages and settings"; `drive.readonly` is "See and
   download all your Google Drive files"
   ([OAuth 2.0 scopes for Google APIs](https://developers.google.com/identity/protocols/oauth2/scopes)).
   Add no other scope. A change can take up to 24 hours to apply.

## Enable it

Store the key as one line (a JSON key file is valid JSON on one line once minified):

```sh
python3 -c "import json,sys; print(json.dumps(json.load(open(sys.argv[1])), separators=(',', ':')))" key.json \
  | ordo secrets set GOOGLE_WORKSPACE_SA_KEY --from-stdin
```

Then delete `key.json`. In `ordo.yaml`:

```yaml
plugins: [..., google-workspace-mcp]
site:
  GOOGLE_WORKSPACE_MCP_USER: auditor@example.com   # the account the server reads as
```

`ordo apply`. Without the site key the render is refused; without the secret the apply is refused,
naming it.

The key reaches the `mcp-google-workspace` container as a read-only file
(`/run/secrets/google_workspace_sa_key`). It is in no rendered file and not in `docker inspect`.

## Who can use it

Keys with `mcp_servers: all` (Hermes and the edge key) see the server once it is enabled. Tools
reach Hermes as `gateway__google_workspace-<tool>`.

## Allowed tools

`search_gmail_messages`, `get_gmail_message_content`, `get_gmail_messages_content_batch`,
`get_gmail_thread_content`, `get_gmail_threads_content_batch`, `list_gmail_labels`,
`search_drive_files`, `list_drive_items`, `get_drive_file_content`, `get_drive_file_permissions`,
`check_drive_file_public_access`, `get_drive_shareable_link`.

Each requests exactly `gmail.readonly` or `drive.readonly`. Three tools the image registers in
read-only mode are left out: `start_google_auth` (an interactive sign-in, unused with a service
account), and `get_gmail_attachment_content` and `get_drive_file_download_url`, which write the
fetched file to the container's disk.

## What it cannot do

- Send, draft, label, archive or delete mail; create or change filters.
- Create, edit, move, share or delete a Drive file.
- Read as any account but `GOOGLE_WORKSPACE_MCP_USER`: the server refuses another subject.

## What to know before enabling it

- **The key is wider than the server.** Domain-wide delegation lets the holder of the key read
  the mail and the Drive files of every account in the domain, for the two scopes. The server
  only ever signs in as the configured account, but a leaked key is not bound by that. Use a
  dedicated service account, keep the key in the secret store only, and rotate it (delete the key
  in Google Cloud, create a new one, `ordo secrets set`) if it may have leaked.
- **Mail and file content is untrusted input.** Whatever the configured account receives reaches
  the agent that reads it. Point the plugin at an account whose mail you want an agent to read.
- **The container can reach the network.** It calls Google's APIs, so it joins the stack network
  (see `SECURITY.md`, "MCP SSRF").

## Upgrading

Bump the tag and the digest together (`docker buildx imagetools inspect <name:tag>` gives the
index digest), read the release notes in between, and compare the new release's tool list with the
allowlist. `tests/substrate/test_readonly_mcp_plugins.py` fails on an allowed tool that is not
named as a read.
