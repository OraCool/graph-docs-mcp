# Changelog

## 0.3.0

- `docs_read_text` also reads UTF-8 text files: `.txt`, `.md`, `.html`, `.htm` (BOM removed, content returned as is,
  cut at `MAX_TEXT_CHARS`). Other encodings are refused (`template_unsupported`), never guessed.

## 0.1.0 (unreleased)

- MCP server (streamable HTTP, stateless) for documents in one SharePoint/OneDrive library via Microsoft Graph.
- App-only auth through a managed identity; no secrets, no user tokens.
- Ten tools: `docs_list`, `docs_read_text`, `docs_fill_template`, `docs_convert_to_pdf`, `docs_replace_text`,
  `docs_write_xlsx`, `docs_copy`, `docs_move`, `docs_create_folder`, `docs_stamp_pdf`.
- Safety: creates never overwrite, overwrites need `If-Match`, no delete anywhere, protected name prefixes,
  PDF checks before upload, folder moves need confirmation.
- Logs at WARNING and above only; never paths, names, values or contents.
