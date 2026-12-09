# Jira_Url_Linker

Preview and add named HTTP(S) links to Jira issues from CSV, TSV, TXT, or Excel sources. Review every destination before confirming the link operation.

## Requirements

- Python 3.10 or later, `uv`, and a modern browser.
- Network access to Jira when adding links. The first `uv` run may also need network access to download Python dependencies.
- Jira access and permission to add links to the issue. The Jira skill must be configured for the same server as the issue URL.
- A source with `ID`, `Name`, and `URL` columns. CSV, TSV, delimited TXT, and Excel `.xlsx` files are supported. The URL can point to any HTTP or HTTPS destination.

The preview works without contacting Jira. The bundle contains the application and its Jira skill dependencies, but no credentials or CSV files. Keep the hidden `.github` folder when copying or archiving the bundle.

## Configure Jira Access

If the Jira skill is already configured for your account and the target server, no additional setup is needed. Otherwise, from this folder, run the bundled setup utility:

```bash
python3 .github/skills/jira/scripts/core/jira-setup.py
```

If your environment allows `uv` dependency downloads, this also works:

```bash
uv run --script .github/skills/jira/scripts/core/jira-setup.py
```

Follow its prompts directly in your terminal. Do not put credentials in the CSV, the application folder, chat, or command-line arguments. The utility stores account configuration outside this folder. Windows SSO may be available where supported by your Jira environment. A Jira login in the browser does not automatically authenticate this application, and a Linux container cannot use the Windows browser's SSO session directly. Configure access where the Python server runs.

To check the configuration and connection without changing Jira:

```bash
python3 .github/skills/jira/scripts/core/jira-validate.py --verbose
```

If your environment allows `uv` dependency downloads, this also works:

```bash
uv run --script .github/skills/jira/scripts/core/jira-validate.py --verbose
```

## Start the Application

From this folder, run:

```bash
python3 jira_url_linker.py --port 0
```

Open the `http://127.0.0.1:.../` address printed in the terminal. Keep the terminal running while you use the application. Press `Ctrl+C` in that terminal to stop it. `--port 0` chooses an available port; omit it to use port `18793`.

The HTML page needs the local Python server. Opening the HTML file directly does not start the application.

## Preview and Add Links

1. Enter the full Jira issue URL, for example `https://jira.example.com/tracker08/browse/PROJ-123`.
2. Select a CSV, TSV, delimited TXT, or Excel `.xlsx` source. The source must contain `ID`, `Name`, and `URL` columns; `.xlsx` workbooks may contain the table on any worksheet. Start with the [CSV input template](jira_url_linker_input_template.csv) and add one row per URL.
3. Select **Preview links**. Check the target issue, link count, IDs, names, and destination URLs. Preview does not create links.
4. Optionally use **Search preview** to inspect specific rows. Search changes only the display: **all** links in the preview are submitted, not just the visible rows.
5. To proceed, enter the displayed issue key exactly in **Issue key**, then select **Add links to Jira**. This changes the Jira issue.
6. Wait for the result. The application skips matching URLs already present on the issue and verifies each newly created link. The result shows the number of verified new links.

The Jira command also checks that the issue URL matches the configured Jira server and that Jira returns the requested issue. For the example above, the configured server must include `/tracker08`, for example `https://jira.example.com/tracker08`. If the CSV or Jira URL is changed, generate a new preview before confirming.

## Troubleshooting

- **The page does not open:** make sure the server is running and open the exact address printed in its terminal. Use `--port 0` if the default port is occupied.
- **The source is rejected:** check that it is CSV, TSV, delimited TXT, or `.xlsx` and contains the `ID`, `Name`, and `URL` headers, numeric IDs, nonempty names, and valid HTTP or HTTPS URLs. URL hosts and paths are not restricted. Legacy `.xls` workbooks and URL-only lists are not supported. The request size limit is 10 MiB, including the JSON wrapper around the source.
- **Add links to Jira is disabled:** generate a preview and enter its issue key exactly.
- **Jira access fails:** check network access, account permissions, and the configured server with the validation command above. The Jira server must match the issue URL, including its context path. Configure authentication in the environment where the application runs.
- **Jira did not return an authenticated user profile:** verify the setup uses the Jira base URL, such as `https://jira.example.com/tracker08`, without `/browse/` and an issue key. Check the network and proxy configuration and the authentication method. The response alone does not establish that the token is invalid.
- **The operation stops or times out:** some links may already have been created. Check the issue in Jira before retrying; the page reports how many new links were verified before stopping. A new preview is required to retry.
- **Links appear in a different issue:** stop and check the URL and target issue shown in the preview before submitting again.

## Data Handling

The application listens on the local loopback address. It holds the preview in memory and creates temporary CSV files for parsing and submission; those files are removed when the operation completes normally. The Jira command sends names and URLs to Jira only after confirmation. No credentials are included in the bundle.
