# Draw a very long conversation in about a second

**Decision.** The reader draws a long Session in three ways it did not before:

1. **A folded message's full text is drawn when the fold opens**, not with the page. Its
   preview is read from Marked's output in an inert template; when the source has no raw HTML
   that text is identical to the one read from the sanitized HTML, and when it has raw HTML the
   preview still comes from the sanitized HTML (`lazyFoldPreview`). Every path that opens a fold
   draws it first: the click, in-conversation find (which draws all of them before searching),
   a live redraw that keeps a fold open, and a `MutationObserver` on the overlay as a net for
   any other.
2. **From 1,500 turns a conversation is `.conv-long`**: blocks off screen get
   `content-visibility: auto` (the browser does not lay them out until they come near the
   viewport) and the exact previews are filled in right after the page is drawn, nearest the
   reading position first, a few milliseconds at a time. Until then a block shows the start of
   the message as written. Find fills every preview before it searches. Programmatic scrolling
   (navigation, find, "latest", the source toggle, a live redraw that holds the reading
   position) re-applies its position for a few frames, because a block's real height is known
   only once it is drawn; a position is held by the block at the top of the viewport, not by a
   pixel offset. Before landing anywhere (a jump, "latest", a restored position) the previews
   around the target are filled first and the filler continues from there, so blocks drawn at
   the landing place do not change height after the position has settled.
3. **A live update of a single-file conversation redraws only from the first block that
   changed** (`patchConvTurns`); every element above it, with its fold and tool state and its
   drawn height, is kept. A change anywhere earlier (a rewind) redraws from there; a body that
   does not match what was drawn is drawn whole.

**Rationale.** On a 1,200-turn, 320 MB Session (10,239 turns, 6,181 blocks) the reader spent
about 3.3 s after the server answered: 1.1 s building HTML (Markdown sanitizing of 1,300 folded
messages most of it), 0.3 s parsing 38 MB of HTML into 151,000 nodes (69,000 of them hidden
full texts), and 1.2 s laying out the page. A live update of that Session redrew all of it.
`content-visibility` cut the layout to 20 ms in isolation, and deferring the previews moved
0.6 s of preview work after the first paint.

**Alternatives and why rejected.**
- *Paging the transcript.* Changes what the reader shows and how `[U#]`, find and links work.
- *Computing previews from Marked tokens without HTML.* Exact equality with the DOM text was not
  achievable without re-implementing HTML whitespace and entity handling.
- *Skipping sanitization of previews unconditionally.* The sanitizer removes raw HTML elements
  and their text; the preview would differ for messages that contain raw HTML.
- *`content-visibility` for every conversation.* Containment clips paint at a block's edge (the
  active-message ring is drawn inside the block in `.conv-long`), and pixel-offset position
  restoring needs the anchor-based version; limited to the conversations that need it.

**Evidence.** On the maintainer's library, in a real browser:
- Previews: the lazy path and the sanitized path gave identical text for all 1,834 folded
  messages of four sizeable Sessions (37 with raw HTML took the sanitized path), and Marked's
  `parser(lexer(text))` equalled `parse(text)` for all of them.
- After the previews are filled, the page's 6,181 blocks are identical to a full render.
- Live updates (same data, appended turns, a growing tool group, a change 5,000 turns back, and
  back again) redrew in 30-280 ms instead of about a second, each identical to a full render,
  with the first element kept.
- Find on the 1,200-turn Session gave identical counts on the old and new build for five
  queries (5 to 82,741 matches, the same number of folds opened).
- Navigation to message 1,000 (also right after opening, with 1,321 previews still pending),
  the "latest" button and the source toggle held their position exactly (0 px drift after the
  settling fix; 923 px before it), in the overlay and on the full page. Fold opening, find and
  a multi-file window were checked in the overlay too.
- Opening the 1,200-turn Session: full page 3.3 s -> 1.0 s, overlay 3.2 s -> 1.1 s (median of 4);
  other Sessions unchanged.
- `tests/long_conversation_test.js`: four deliberate breaks (raw-HTML detection, the kept
  block, the deferred text, the lexer/parser path) each fail it.

**What remains.** The first open of such a Session after a server restart still waits about 2 s
for the server to parse the file. Previews of a very long Session show the message's opening
words for up to a second after the page appears.

**Commit.** (see the merge of this change)
