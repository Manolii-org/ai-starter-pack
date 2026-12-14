import datetime as dt
import importlib.util
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("gha_cost_sample", ROOT / "scripts/gha-cost-sample.py")
sampler = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sampler)


class RunsClient:
    def __init__(self, timestamps):
        self.rows = [
            {"id": idx, "created_at": value, "run_attempt": 2}
            for idx, value in enumerate(timestamps, start=1)
        ]
        self.queries = []

    def get(self, url, **options):
        assert options == {"use_cache": False}
        values = {key: val[0] for key, val in parse_qs(urlparse(url).query).items()}
        self.queries.append(values)
        start, last = values["created"].split("..")
        rows = [row for row in reversed(self.rows) if start <= row["created_at"] <= last]
        count = min(len(rows), sampler.RUN_SEARCH_LIMIT)
        per_page = int(values["per_page"])
        offset = per_page * (int(values["page"]) - 1)
        return {"workflow_runs": rows[offset:min(offset + per_page, count)], "total_count": count}


def test_busy_day_splits_until_all_runs_are_listed_once():
    start = dt.datetime(2026, 12, 4, tzinfo=dt.timezone.utc)
    seconds = [0, 43199, 43200, 86399] + list(range(500, 1600)) + list(range(43500, 44450))
    timestamps = [(start + dt.timedelta(seconds=value)).strftime("%Y-%m-%dT%H:%M:%SZ") for value in sorted(seconds)]
    client = RunsClient(timestamps)

    rows, incomplete = sampler.list_runs_for_day(client, "owner/repo", 123, "2026-12-04", event="push")

    assert not incomplete
    assert rows == list(reversed(client.rows))
    assert len({row["id"] for row in rows}) == len(seconds)
    assert all(query["event"] == "push" for query in client.queries)
    assert any(query["created"].startswith("2026-12-04T12:00:00Z") for query in client.queries)


def test_quiet_day_uses_normal_pagination():
    client = RunsClient(["2026-12-04T00:00:01Z"] * 101)

    rows, incomplete = sampler.list_runs_for_day(client, "owner/repo", 123, "2026-12-04")

    assert not incomplete
    assert rows == list(reversed(client.rows))
    assert [query["page"] for query in client.queries] == ["1", "2"]


def test_unsplittable_burst_is_reported_incomplete():
    client = RunsClient(["2026-12-04T00:00:01Z"] * (sampler.RUN_SEARCH_LIMIT + 1))

    rows, incomplete = sampler.list_runs_for_day(client, "owner/repo", 123, "2026-12-04")

    assert incomplete
    assert len(rows) == sampler.RUN_SEARCH_LIMIT


def test_distributed_copies_match():
    canonical = (ROOT / "scripts/gha-cost-sample.py").read_bytes()
    for prefix in ("registry/platform/framework", "plugin/manolii-framework"):
        assert (ROOT / prefix / "scripts/gha-cost-sample.py").read_bytes() == canonical
