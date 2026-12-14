from __future__ import annotations

from ..fmt import count, size
from . import UP, WARN, Module, Reading, Request, Response, Row, key_problem


class Paperless(Module):
    id = "paperless"
    name = "Paperless-ngx"
    default_ports = (8000,)
    processes = r"paperless\.asgi|--app paperless|^postgres: \S+ paperless "
    key_hint = "document and inbox counts, worker health"
    signature = Request("/accounts/login/")

    def matches(self, r: Response) -> bool:
        return r.ok and "Paperless-ngx" in r.body

    def requests(self, key):
        if not key:
            return {"login": self.signature}
        auth = {"Authorization": f"Token {key}", "Accept": "application/json"}
        return {
            "login": self.signature,
            "stats": Request("/api/statistics/", auth),
            "status": Request("/api/status/", auth, every=300),  # it pings the workers, about a second
        }

    def read(self, r, has_key):
        rows = []
        state = UP if r["login"].status < 500 else WARN
        summary, total = "", None
        if has_key:
            if s := r["stats"].obj():
                total, inbox = s.get("documents_total", 0), s.get("documents_inbox")
                summary = f"{count(total)} documents"
                rows.append(Row("Documents", count(total)))
                if inbox is not None:
                    rows.append(Row("In inbox", count(inbox)))
                for name, label in (
                    ("tag_count", "Tags"),
                    ("correspondent_count", "Correspondents"),
                    ("document_type_count", "Document types"),
                ):
                    if isinstance(s.get(name), int):
                        rows.append(Row(label, count(s[name])))
            if s := r["status"].obj():
                if v := s.get("pngx_version"):
                    rows.append(Row("Version", str(v)))
                if free := (s.get("storage") or {}).get("available"):
                    rows.append(Row("Free space", size(free)))
                tasks, database = s.get("tasks") or {}, s.get("database") or {}
                checks = {"Database": database.get("status")} | {
                    label: tasks.get(name)
                    for name, label in (
                        ("redis_status", "Queue"),
                        ("celery_status", "Worker"),
                        ("index_status", "Search index"),
                        ("classifier_status", "Classifier"),
                        ("sanity_check_status", "File check"),
                    )
                }
                checks = {label: str(v) for label, v in checks.items() if v}
                bad = {label: v for label, v in checks.items() if v != "OK"}
                if checks and not bad:
                    rows.append(Row("Health", f"all {len(checks)} checks OK", UP))
                for label, v in bad.items():
                    rows.append(Row(label, v.lower(), WARN))
                    if label != "File check" or v == "ERROR":  # it also warns when it never ran
                        state, summary = WARN, f"{label.lower()} problem"
            if problem := key_problem([r["stats"], r["status"]]):
                rows.append(problem)
        return Reading(state, summary, rows, total)
