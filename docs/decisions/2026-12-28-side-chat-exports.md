# 2026-12-28 — A side chat is exported as itself, and a local export is saved, not downloaded

## Decision

**1. Claude and Codex side chats export the same way.** `sources/side_chat.py` is the one
place that decides it, for the Markdown copy, the anchored download, both handoffs and CLI
`context` / `follow` / `observe`. By default an export holds:

- the side chat's own records, with `[U#]` counted from its first question;
- a pointer: the parent's session ID (and title, for Claude), where the side chat left it, and
  the local file and lines that hold the earlier part;
- the parent's last exchange before the branch point, quoted with `> ` and cut at 4,000
  characters a side. A turn slice or a later cursor leaves the quote out.

`with_parent=1` on the export routes, `--with-parent` on `context`, and "Include the parent
session" in the export menu add the parent's part. They are refused for any other session.

**2. A Claude side chat is cut only where the branch point is proven.** Claude Desktop marks
the session (`spawnedFrom.btw`; a title is never evidence) and copies the parent's records
into the new file. Two facts can prove where the copy ends: a copied record keeps the parent's
`sessionId`, and its `uuid` is in the parent's own file. The copy must be one leading run, and
no record after it may be in the parent. A rewind inside the side chat re-stamps the copy, so
the uuids alone are then enough; a parent that is gone leaves the stamps alone. When neither
proves it, or they disagree, the export holds the whole file and says why.

**3. "For a tool on this Mac" saves the file and copies its path.** `POST
/api/sessions/:id/export` writes the local handoff to `exports/` beside the state file and
answers with the path. The name is `<title>-<session id>[-whole-conversation][-with-parent].txt`:
exporting again replaces that file, so a path already pasted somewhere stays good and copies do
not pile up. The route is a POST under the same Host, Origin, Fetch-Site and Content-Type checks
as every other write; the client picks a variant, never a folder or a file name. Files are
readable by the user only.

User forks are unchanged: a Codex fork still exports its own part with the pointer alone, and a
Claude fork still exports its whole file.

## Rationale

- On one maintainer machine all 284 Claude side chats could be cut: 283 were compared with a
  separate script that read stamps and uuids independently, and both gave the same line for
  every one. The median Markdown export of a sample fell from about 91,000 to 4,400 characters.
- The pointer alone was not enough. A side chat's first question is usually about the last
  reply ("what does that mean?"), so a reader of the export could not tell what it was about.
- The browser download asked where to save, and the person then had to find the file and its
  path to hand it to a tool. The path was the only thing they wanted.

## Alternatives & why rejected

1. **Keep the parent out entirely**, as `2026-12-10-codex-side-chat-export.md` chose
   (its alternative 2). The maintainer reversed that for side chats: one exchange, quoted and
   labelled as the parent's, is context, not a second account of the parent.
2. **Cut at the reader's `fork_user_index`.** That is an index among human turns, not a line.
   Records between the copy and the first question would land on the wrong side.
3. **Cut where the first timestamp after the side chat's creation falls.** Parents keep
   running while a side chat is opened, so times do not separate the two.
4. **Save exports to Downloads.** macOS can ask for permission when a background service writes
   there, and the folder is not this tool's to fill.
5. **A new file per export.** A date in the name answers "when", which the file already says,
   and leaves the reader to pick between copies.

## Evidence

- `tests/test_side_chat_exports.py`: every surface, both proofs alone, each unproven case, a
  parent that is gone or in another project folder, a side chat saved as two files, a live file
  that grows, and the save route's guards and names. All fixtures are synthetic.
- `tests/test_codex_branch_sessions.py`: the quote and `with_parent` for Codex, and that a fork
  gets neither.
- Opening a side chat costs one extra read of its record stamps (about 1.7 s for a 200 MB file,
  once), then about 20 ms each time it grows.
