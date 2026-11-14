# Blank

`frontend/index.html` is the whole page: plain HTML, with no framework and no build. It's served as
it is, and a change to it goes live a moment later. Other files beside it (CSS, JavaScript, images)
are served too, at the same paths.

It has no server of its own: for an API and a database, start from the Python or Node starter
instead, or add a `backend/` like theirs. A `frontend/package.json` (with a build that makes
`dist/index.html`, as Vite does) turns it into a page that's built.
