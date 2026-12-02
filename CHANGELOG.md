# Changelog

## 0.3.0

- `docs_xlsx_begin` / `docs_xlsx_append` / `docs_xlsx_commit`: write a large workbook in small calls through a
  server-side draft (in memory, 30-minute idle expiry, at most 4 drafts). A refused chunk changes nothing; the
  library is touched only at commit, with the same create / `If-Match` rules as `docs_write_xlsx`.
- `column_formulas` on a sheet: one formula template per column (`{r}` = row number), filled into every non-empty
  data row that has no value in that column. Checked like other formulas; generated cells count toward the cell cap.

## 0.1.0 (unreleased)

- MCP server (streamable HTTP, stateless) for documents in one SharePoint/OneDrive library via Microsoft Graph.
- App-only auth through a managed identity; no secrets, no user tokens.
- Ten tools: `docs_list`, `docs_read_text`, `docs_fill_template`, `docs_convert_to_pdf`, `docs_replace_text`,
  `docs_write_xlsx`, `docs_copy`, `docs_move`, `docs_create_folder`, `docs_stamp_pdf`.
- Safety: creates never overwrite, overwrites need `If-Match`, no delete anywhere, protected name prefixes,
  PDF checks before upload, folder moves need confirmation.
- Logs at WARNING and above only; never paths, names, values or contents.
