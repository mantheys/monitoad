# Writing a module

A module teaches monitoad one service. It is one file in `src/monitoad/modules/`
with one class, added to `ALL` in `modules/__init__.py`.

```python
from . import UP, WARN, Module, Reading, Request, Row


class Example(Module):
    id = "example"
    name = "Example"
    default_ports = (1234,)
    processes = r"^example-server"          # its command lines, for memory and CPU use
    key_hint = "item counts"
    signature = Request("/api/ping")

    def matches(self, r):                    # detect
        return r.obj().get("app") == "example"

    def requests(self, key):                 # what to fetch on each refresh
        reqs = {"ping": self.signature}
        if key:
            reqs["stats"] = Request("/api/stats", {"Authorization": f"Bearer {key}"})
        return reqs

    def read(self, r, has_key):              # state, overview text, detail rows
        stats = r["stats"].obj() if has_key else {}
        rows = [Row("Items", str(stats["items"]))] if "items" in stats else []
        return Reading(UP if self.matches(r["ping"]) else WARN, "", rows, stats.get("items"))
```

## Rules

- `signature` must work without a login and must be unique to the service. A 200 is not enough.
- Only GET requests, and only ones that change nothing.
- `Response.obj()` returns `{}` for errors and non-JSON, so read fields with `.get()`.
- A service that does not answer at all is shown as down without calling `read()`.
- Give slow or expensive requests `every=300`, so a good answer is reused for five minutes.
- Show no personal data: counts, not user names, titles or file paths. Device names are fine.
- The last value of `Reading` is an optional total. Its change over the last 30 days is shown.
- Do not request settings that can hold passwords, even if you would not show them.
- Add fake answers for the service to `tests/test_monitoad.py`.
