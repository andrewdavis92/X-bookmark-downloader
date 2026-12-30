"""A small stand-in for the X API, following its published v2 documentation.

Run directly to serve it for a manual check: python tests/fake_x.py PORT
"""

import base64
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

JPEG = b"\xff\xd8\xff\xe0" + b"photo" * 50 + b"\xff\xd9"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4000


class FakeX:
    def __init__(self, port=0, host="127.0.0.1", media_host=None):
        self.requests = []       # (path, query) of every API call
        self.downloads = []      # paths of media fetched
        self.access = "access-0"
        self.refresh = "refresh-0"
        self.counter = 0
        self.style = "tweet"     # which parameter names are accepted
        self.fail_media = set()  # path fragments answered with 404
        self.api_errors = []     # (status, headers) for the next API calls
        self.deleted = set()
        self.visible = 800       # bookmarks past this many are not listed
        self.can_remove = True
        self.client_secret = "secret"
        self.bookmarks = []
        self.posts = {}
        self.media = {}
        self.users = {"1": "me"}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.do_GET(body=False)

            def do_GET(self, body=True):
                fake.handle_get(self, body)

            def do_DELETE(self):
                fake.handle_delete(self)

            def do_POST(self):
                fake.handle_token(self)

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://{media_host or '127.0.0.1'}:{self.port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    # -- content

    def add_post(self, post_id, author="alice", media=(), quotes=None, bookmark=True, text=None):
        author_id = str(100 + sum(map(ord, author)))
        self.users[author_id] = author
        post = {"id": post_id, "text": text or f"post {post_id}", "author_id": author_id,
                "created_at": "2026-12-01T10:00:00.000Z"}
        keys = []
        for i, kind in enumerate(media):
            key = f"3_{post_id}{i}"
            item = {"media_key": key, "type": kind}
            if kind == "photo":
                item["url"] = f"{self.url}/media/{post_id}{i}.jpg"
            else:
                item["variants"] = [
                    {"content_type": "application/x-mpegURL", "url": f"{self.url}/v/{key}.m3u8"},
                ] + [
                    {"content_type": "video/mp4", "bit_rate": rate,
                     "url": f"{self.url}/vid/{size}/{key}.mp4?tag=12"}
                    for rate, size in ((632000, "640x360"), (2176000, "1280x720"))
                ]
            self.media[key] = item
            keys.append(key)
        if keys:
            post["attachments"] = {"media_keys": keys}
        if quotes:
            post["referenced_tweets"] = [{"type": "quoted", "id": quotes}]
        self.posts[post_id] = post
        if bookmark:
            self.bookmarks.insert(0, post_id)  # newest first

    # -- answers

    def _send(self, h, status, body, headers=None, with_body=True):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        h.send_response(status)
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        if with_body:
            h.wfile.write(data)

    def _render(self, ids, expand):
        """Posts as X returns them: bare unless fields were asked for."""
        if not expand:
            return {"data": [{"id": i, "text": self.posts[i]["text"]} for i in ids]}
        posts = [dict(self.posts[i]) for i in ids]
        quoted = [dict(self.posts[r["id"]]) for p in posts
                  for r in p.get("referenced_tweets", [])
                  if r["id"] in self.posts and r["id"] not in self.deleted]
        # Only the older names can also expand the author and media of a quoted post
        detailed = posts + (quoted if self.style == "tweet" else [])
        keys = [k for p in detailed for k in p.get("attachments", {}).get("media_keys", [])]
        includes = {
            "users": [{"id": u, "username": self.users[u], "name": self.users[u]}
                      for u in {p["author_id"] for p in detailed}],
            "media": [self.media[k] for k in keys],
            "tweets": quoted,
        }
        if self.style == "post":
            for p in posts + quoted:
                if "referenced_tweets" in p:
                    p["referenced_posts"] = p.pop("referenced_tweets")
            includes["posts"] = includes.pop("tweets")
        return {"data": posts, "includes": includes}

    def handle_get(self, h, with_body):
        url = urlparse(h.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path.startswith(("/media/", "/vid/")):
            self.downloads.append(h.path)
            if any(f in url.path for f in self.fail_media):
                return self._send(h, 404, b"", with_body=with_body)
            video = url.path.startswith("/vid/")
            return self._send(h, 200, MP4 if video else JPEG,
                              {"Content-Type": "video/mp4" if video else "image/jpeg"}, with_body)

        self.requests.append((url.path, query))
        if h.headers.get("Authorization") != f"Bearer {self.access}":
            return self._send(h, 401, {"title": "Unauthorized", "status": 401})
        if self.api_errors:
            status, headers = self.api_errors.pop(0)
            return self._send(h, status, {"detail": f"forced {status}"}, headers)
        wrong = "post.fields" if self.style == "tweet" else "tweet.fields"
        if wrong in query:
            return self._send(h, 400, {"detail": f"unknown parameter {wrong}"})
        expand = "expansions" in query

        if url.path == "/2/users/me":
            return self._send(h, 200, {"data": {"id": "1", "username": "me", "name": "Me"}})
        if url.path == "/2/users/1/bookmarks":
            size = int(query["max_results"])
            if not 1 <= size <= 100:
                return self._send(h, 400, {"detail": "max_results out of range"})
            start = int(query.get("pagination_token", "0"))
            listed = self.bookmarks[:self.visible]
            ids = listed[start:start + size]
            body = self._render(ids, expand)
            body["meta"] = {"result_count": len(ids)}
            if start + size < len(listed):
                body["meta"]["next_token"] = str(start + size)
            if not ids:
                body.pop("data")
            return self._send(h, 200, body)
        if url.path.startswith("/2/tweets/"):
            post_id = url.path.rsplit("/", 1)[1]
            if post_id in self.deleted or post_id not in self.posts:
                return self._send(h, 200, {"errors": [{"title": "Not Found Error"}]})
            body = self._render([post_id], expand)
            body["data"] = body["data"][0]
            return self._send(h, 200, body)
        return self._send(h, 404, {"title": "Not Found"})

    def handle_delete(self, h):
        self.requests.append((h.path, {"method": "DELETE"}))
        if not self.can_remove:
            return self._send(h, 403, {"detail": "missing scope bookmark.write"})
        if self.api_errors:
            status, headers = self.api_errors.pop(0)
            return self._send(h, status, {"detail": f"forced {status}"}, headers)
        self.bookmarks.remove(h.path.rsplit("/", 1)[1])
        return self._send(h, 200, {"data": {"bookmarked": False}})

    def handle_token(self, h):
        form = parse_qs(h.rfile.read(int(h.headers["Content-Length"])).decode())
        form = {k: v[0] for k, v in form.items()}
        expected = "Basic " + base64.b64encode(f"client:{self.client_secret}".encode()).decode()
        ok = (h.headers.get("Authorization") == expected if self.client_secret
              else form.get("client_id") == "client")
        if form["grant_type"] == "refresh_token":
            ok = ok and form["refresh_token"] == self.refresh
        else:
            ok = ok and form["code"] == "good-code" and bool(form.get("code_verifier"))
        if not ok:
            return self._send(h, 400, {"error": "invalid_request",
                                       "error_description": "Value passed was invalid"})
        self.counter += 1  # both tokens change, and the old ones stop working
        self.access = f"access-{self.counter}"
        self.refresh = f"refresh-{self.counter}"
        return self._send(h, 200, {"access_token": self.access, "refresh_token": self.refresh,
                                   "expires_in": 7200, "token_type": "bearer"})


if __name__ == "__main__":
    fake = FakeX(int(sys.argv[1]), host="0.0.0.0",
                 media_host=sys.argv[2] if len(sys.argv) > 2 else None)
    fake.add_post("900", "bob", ["photo"], bookmark=False)
    fake.add_post("1001", "alice", ["photo", "photo"])
    fake.add_post("1002", "carol", ["video"])
    fake.add_post("1003", "dave", quotes="900")
    print(f"serving on {fake.url}", flush=True)
    threading.Event().wait()
