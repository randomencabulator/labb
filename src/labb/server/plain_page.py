"""A plain page the server answers a browser with itself, outside the web app: where an integration or
an MCP client's sign-in sends someone back to, when there's only something to say"""

from fastapi.responses import HTMLResponse


def page(heading: str, body: str, status: int = 200) -> HTMLResponse:
    """`body` is HTML: escape what it shows that came from a request"""
    return HTMLResponse(f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>labb</title>"
                        f"<body style='font:16px system-ui;max-width:40em;margin:3em auto;padding:0 16px'>"
                        f"<h1>{heading}</h1>{body}", status_code=status)
